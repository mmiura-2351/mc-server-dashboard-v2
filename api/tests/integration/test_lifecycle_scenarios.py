"""Lifecycle SCENARIO tests: chain operator flows across use cases (issue #207).

The cited bugs (#206 stop->start, #197+#205 EULA repair, #217 timeout-unassign)
share one shape: each use case passes in isolation against a fabricated row, but
the *row state one use case leaves behind* breaks the next. The unit tests in
``tests/servers/test_lifecycle.py`` pin each use case alone; the repository tests
in ``tests/integration/test_lifecycle_repositories.py`` pin each SQL write alone.
Neither chains a realistic operator sequence over ONE persisted row.

These tests close that gap. They run the real use cases (StartServer / StopServer)
against the real repositories + UnitOfWork + the real ServersServerStateSink over
a real PostgreSQL row, with a fake control plane for command dispatch (the network
seam) and -- except where storage is the point -- a fake file store. They assert
the row-state invariant that links one use case to the next, so a regression that
only shows up in the *handoff* between use cases is caught structurally.

DB-gated (TESTING.md Section 5): run only when ``MCD_TEST_DATABASE_URL`` is set
(the CI Postgres service), skipped otherwise.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import Community
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as CommunityCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import CommunityName
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters.control_plane import ControlPlaneState
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.fleet.domain.real_time_events import EventStream
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters.clock import SystemClock
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.late_snapshot_result_sink import (
    ServersLateSnapshotResultSink,
)
from mc_server_dashboard_api.servers.adapters.server_state_sink import (
    ServersServerStateSink,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    StartServer,
    StopServer,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.reconciler import RunReconcilerTick
from mc_server_dashboard_api.servers.application.release_held_server import (
    ReleaseHeldServer,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    RunSnapshotCadenceTick,
)
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.stop_dispatch_refusals import (
    StopDispatchRefusals,
)
from mc_server_dashboard_api.servers.application.stop_intents import (
    StopIntentCounter,
)
from mc_server_dashboard_api.servers.application.unannounced_refusals import (
    UnannouncedRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    UnavailableWorkerState,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    FinalSnapshotRefusedError,
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
    StoreStamp,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    WorkerId,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from tests.audit.fakes import RecordingAuditRecorder
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.contract_table import worker_message, worker_status
from tests.servers.fakes import (
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
    FakeVersionValidator,
)
from tests.storage.helpers import drain, read_tar

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
# The API's control-plane listener started long before each scenario (issue #3916).
_STARTED_LONG_AGO = _NOW - dt.timedelta(days=1)


class _AdvancingClock(Clock):
    """A clock that advances one second on every ``now()`` call.

    Production wall-clock time always moves forward between use cases, so a later
    observed-state write is stamped after an earlier one and the repository's
    monotonic guard (issue #216, ``observed_at < new``) accepts it. A single fixed
    instant shared across a chain would instead make every cross-use-case write
    collide on the guard and be silently dropped -- a test artifact, not the
    behaviour under test. A monotonically advancing clock models real time so the
    chain exercises the guard exactly as production does.

    Each call across the WHOLE chain must advance, so one instance is shared by
    every use case and sink in a test.
    """

    def __init__(self, start: dt.datetime) -> None:
        self._next = start

    def now(self) -> dt.datetime:
        current = self._next
        self._next = current + dt.timedelta(seconds=1)
        return current

    def set(self, at: dt.datetime) -> None:
        """Make the next ``now()`` return exactly ``at`` (a timed reconciler tick)."""

        self._next = at

    def monotonic(self) -> float:
        return 0.0


class _StoreGeneration(StoreGenerationReader):
    """A store generation a scenario can move, shared by every seam that reads it."""

    def __init__(self, generation: int) -> None:
        self.generation = generation

    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        return StoreStamp(self.generation)

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        return True


class _PublishingControlPlane(FakeControlPlane):
    """A fake whose successful snapshot publishes: the store generation advances.

    The held inventory is left as it was, as the real registry leaves it for a
    stopped-id publish (the Worker declares no held generation once it drops the
    scratch, CONTROL_PLANE.md Section 5.1), so the entry goes stale.
    """

    def __init__(
        self,
        store: _StoreGeneration,
        *,
        place_to: WorkerId,
        held: dict[tuple[WorkerId, ServerId], int],
    ) -> None:
        super().__init__(place_to=place_to, held=held)
        self._store = store

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        outcome = await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )
        if outcome.success:
            self._store.generation += 1
        return outcome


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


def _create_server_use_case(
    engine: AsyncEngine,
    file_store: FakeFileStore | StorageFileStoreAdapter,
    clock: Clock,
) -> CreateServer:
    return CreateServer(
        uow=ServersUnitOfWork(
            create_session_factory(engine), InProcessRealTimeEvents()
        ),
        clock=clock,
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=PortRange(start=25565, end=25664),
    )


def _start_server_use_case(
    engine: AsyncEngine,
    control_plane: FakeControlPlane,
    clock: Clock,
    store_generation: StoreGenerationReader | None = None,
) -> StartServer:
    return StartServer(
        uow=ServersUnitOfWork(
            create_session_factory(engine), InProcessRealTimeEvents()
        ),
        control_plane=control_plane,
        clock=clock,
        jar_provisioner=FakeJarProvisioner(),
        store_generation=store_generation or FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )


def _restart_server_use_case(
    engine: AsyncEngine, control_plane: FakeControlPlane, clock: Clock
) -> RestartServer:
    return RestartServer(
        uow=ServersUnitOfWork(
            create_session_factory(engine), InProcessRealTimeEvents()
        ),
        control_plane=control_plane,
        clock=clock,
    )


def _stop_server_use_case(
    engine: AsyncEngine,
    control_plane: FakeControlPlane,
    clock: Clock,
    *,
    unrecorded_stops: UnrecordedStops | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> StopServer:
    return StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=ServersUnitOfWork(
            session_factory or create_session_factory(engine),
            InProcessRealTimeEvents(),
        ),
        control_plane=control_plane,
        clock=clock,
        unrecorded_stops=unrecorded_stops or UnrecordedStops(),
    )


def _sink(engine: AsyncEngine, clock: Clock) -> ServersServerStateSink:
    return ServersServerStateSink(
        create_session_factory(engine),
        clock=clock,
        real_time_events=InProcessRealTimeEvents(),
    )


async def _reconciler_tick(
    engine: AsyncEngine,
    control_plane: FakeControlPlane,
    clock: Clock,
    *,
    grace_seconds: int = 0,
    held_start_grace_seconds: int = 0,
    restart_timeout_seconds: int = 0,
    refused_stop_grace_seconds: int = 0,
    store_generation: StoreGenerationReader | None = None,
    unrecorded_stops: UnrecordedStops | None = None,
    stop_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    # Graces default to 0 so a divergence is actionable immediately (the
    # _AdvancingClock already moves time forward between each use case, so the
    # wedged row is past its zero-second grace by the time the tick reads it). The
    # timed scenarios pass the stock graces instead.
    store = store_generation or FakeStoreGenerationReader()
    factory = create_session_factory(engine)
    unrecorded = unrecorded_stops or UnrecordedStops()
    await RunReconcilerTick(
        uow=ServersUnitOfWork(factory),
        make_start_server=lambda: _start_server_use_case(
            engine, control_plane, clock, store
        ),
        make_stop_server=lambda: _stop_server_use_case(
            engine,
            control_plane,
            clock,
            unrecorded_stops=unrecorded,
            session_factory=stop_session_factory,
        ),
        control_plane=control_plane,
        store_generation=store,
        clock=clock,
        stop_refusals=StopDispatchRefusals(),
        unrecorded_stops=unrecorded,
        grace_seconds=grace_seconds,
        held_start_grace_seconds=held_start_grace_seconds,
        refused_stop_grace_seconds=refused_stop_grace_seconds,
        restart_timeout_seconds=restart_timeout_seconds,
        heartbeat_timeout_seconds=30,
        backoff_base_seconds=30,
        backoff_max_seconds=3600,
        listener_started_at=_STARTED_LONG_AGO,
    ).tick()


async def _create_server(
    engine: AsyncEngine,
    file_store: FakeFileStore | StorageFileStoreAdapter,
    clock: Clock,
) -> Server:
    community_id = await _seed_community(engine)
    return await _create_server_use_case(engine, file_store, clock)(
        community_id=CommunityId(community_id),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )


async def _load(engine: AsyncEngine, server_id: ServerId) -> Server | None:
    factory = create_session_factory(engine)
    async with ServersUnitOfWork(factory) as uow:
        return await uow.servers.get_by_id(server_id)


# --- Chain 1: stop->start regression (issue #206) --------------------------


async def test_crash_then_stop_then_start_again_succeeds(engine: AsyncEngine) -> None:
    """create -> start -> worker reports crashed (real sink) -> stop -> start again.

    The #206 regression chain. After the worker crashes, the operator stops the
    server; the stop must clear the assignment (converge + unassign) so the next
    start's unassigned-only compare-and-set can re-place the server rather
    than 409ing forever. Every step runs against the same persisted row.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    first_worker = uuid.uuid4()
    started = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(first_worker)), clock
    )(community_id=community, server_id=server_id)
    assert started.desired_state is DesiredState.RUNNING
    assert started.assigned_worker_id == WorkerId(first_worker)

    # The worker reports it crashed via the REAL sink (the gRPC StatusChange path).
    # Under desired=running this is a divergence the reconciler owns; the sink must
    # keep the assignment (no unassign), so the row stays (running, crashed, worker).
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(first_worker),
        state="crashed",
        observed_at=clock.now(),
    )
    crashed = await _load(engine, server_id)
    assert crashed is not None
    assert crashed.observed_state is ObservedState.CRASHED
    assert crashed.assigned_worker_id == WorkerId(first_worker)

    # The operator stops the crashed server. The worker holds no live instance, so
    # its handleStop answers SERVER_NOT_FOUND; StopServer converges to stopped and
    # clears the assignment (issue #206 / #197).
    stopped = await _stop_server_use_case(
        engine,
        FakeControlPlane(
            outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
        ),
        clock,
    )(community_id=community, server_id=server_id)
    assert stopped.desired_state is DesiredState.STOPPED
    assert stopped.assigned_worker_id is None

    # The persisted row is now unassigned, so the next start re-places (the bug was
    # the assignment sticking and 409ing this start forever).
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


# --- Chain 2: EULA repair (issue #197 + #205 + #208) -----------------------


# 10 fsyncs on the fs backend, at 10 s each plus 30 s (issue #3651).
@pytest.mark.timeout(10 * 10 + 30)
async def test_crash_then_stop_then_write_eula_at_rest_then_start(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    """create (no eula) -> start -> crash -> stop -> write eula.txt at rest (real
    FsStorage) -> start succeeds, and the working set carries eula.txt for hydrate.

    The #197+#205 EULA repair flow. A server created without accepting the EULA
    crashes on first boot because the working set has no ``eula.txt``. The operator
    repairs it by writing ``eula.txt`` through the real file store at rest (the #205
    initialize-first-version path on the working set), which publishes a new
    authoritative version. The next start succeeds, and a hydrate would now ship the
    repaired ``eula.txt`` to the worker.
    """

    clock = _AdvancingClock(_NOW)
    storage = FsStorage(tmp_path)
    file_store = StorageFileStoreAdapter(storage=storage)
    # accept_eula defaults to False: only server.properties is seeded, so the
    # working set exists but is MISSING eula.txt -- the crash cause (issue #197).
    server = await _create_server(engine, file_store, clock)
    server_id = server.id
    community = server.community_id
    storage_scope = (
        StorageCommunityId(community.value),
        StorageServerId(server_id.value),
    )

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    # The worker crashes (a vanilla server exits when eula.txt is missing/false).
    # It reports crashed via the real sink; under desired=running the assignment
    # sticks (the reconciler's divergence), matching chain 1.
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="crashed",
        observed_at=clock.now(),
    )

    # The operator stops the crashed server (no live instance -> SERVER_NOT_FOUND),
    # which converges to stopped and unassigns (issue #206).
    await _stop_server_use_case(
        engine,
        FakeControlPlane(
            outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
        ),
        clock,
    )(community_id=community, server_id=server_id)

    # The working set at rest does NOT carry eula.txt yet (the crash cause).
    before = read_tar(await drain(storage.open_hydrate_source(*storage_scope)))
    assert "eula.txt" not in before

    # The operator writes eula.txt at rest through the real file store (the #205
    # repair path), publishing it into the authoritative working set.
    await file_store.write_file(
        community_id=community,
        server_id=server_id,
        rel_path="eula.txt",
        content=b"eula=true\n",
    )

    # Start succeeds against the repaired, unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)

    # The working set now carries eula.txt: the next hydrate ships the repair to the
    # worker (the bytes the StartServer hydrate would stream).
    after = read_tar(await drain(storage.open_hydrate_source(*storage_scope)))
    assert after["eula.txt"] == b"eula=true\n"


# --- Chain 3: timeout-lost stop unassign (issue #217 + #220) ---------------


async def test_lost_stop_outcome_then_worker_reports_stopped_then_reconciler_clears(
    engine: AsyncEngine,
) -> None:
    """start -> stop whose dispatch outcome is LOST (WorkerUnavailableError after
    the intent committed) -> worker's StatusChange(stopped) arrives via the REAL
    sink (which must NOT unassign) -> reconciler's stale-stop arm clears the
    assignment -> start succeeds.

    The #217 scenario reworked for #847. When the stop dispatch times out, the
    in-band unassign that rode the dispatch outcome is lost: the row lands
    (desired=stopped, still assigned). The owning worker's later
    StatusChange(stopped) used to make the sink clear the assignment in the same
    write -- but that #217 sink-unassign raced the final-snapshot window (bug 1), so
    the sink no longer unassigns. The deliberate recovery is now the reconciler's
    stale-stop arm: a row wedged at (stopped, stopped, assigned) past grace has its
    assignment cleared, after which the next start's unassigned-only CAS succeeds.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    # The stop dispatch's outcome is LOST: the control plane raises
    # WorkerUnavailableError AFTER StopServer committed desired=stopped (and
    # decremented load). The deferred unassign never runs.
    lost_cp = FakeControlPlane(place_to=WorkerId(worker), unavailable_kinds={"stop"})
    with pytest.raises(WorkerUnavailableError):
        await _stop_server_use_case(engine, lost_cp, clock)(
            community_id=community, server_id=server_id
        )

    # The row is now (desired=stopped, still assigned): the lost-outcome window.
    after_stop = await _load(engine, server_id)
    assert after_stop is not None
    assert after_stop.desired_state is DesiredState.STOPPED
    assert after_stop.assigned_worker_id == WorkerId(worker)

    # The owning worker's StatusChange(stopped) arrives via the real sink. It caches
    # observed=stopped but must KEEP the assignment (issue #847 bug 1): unassigning
    # here would race a live final-snapshot window in the normal stop flow.
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopped",
        observed_at=clock.now(),
    )
    converged = await _load(engine, server_id)
    assert converged is not None
    assert converged.observed_state is ObservedState.STOPPED
    assert converged.assigned_worker_id == WorkerId(worker)

    # The reconciler's stale-stop arm recovers the wedge: (stopped, stopped,
    # assigned) past grace -> clear the assignment (no command dispatched).
    await _reconciler_tick(engine, FakeControlPlane(), clock)
    recovered = await _load(engine, server_id)
    assert recovered is not None
    assert recovered.assigned_worker_id is None

    # The next start re-places against the now-unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


async def test_stop_cancelled_mid_snapshot_holds_then_reconciler_clears(
    engine: AsyncEngine,
) -> None:
    """start -> stop whose final snapshot is CANCELLED (client disconnect) ->
    assignment HELD (the upload is still live) -> worker's StatusChange(stopped)
    via the REAL sink keeps it held -> reconciler's stale-stop arm clears it ->
    start succeeds (issue #847 bug 2, cancel path).

    A client disconnect cancels the HTTP-request task at the snapshot await. The
    dispatched snapshot keeps uploading worker-side (the proto has no command-cancel),
    so the stop MUST keep the assignment rather than release the row mid-upload and
    let a racing start re-place elsewhere. The deliberate, grace-bounded recovery is
    the reconciler's stale-stop arm — proven here through the real sink + a real tick.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    class _SnapshotCancelled(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityCommunityId,  # type: ignore[override]
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            # The client disconnects: the request task is cancelled at this await.
            raise asyncio.CancelledError

    # The stop confirms (process gone), then the final snapshot await is cancelled.
    with pytest.raises(asyncio.CancelledError):
        await _stop_server_use_case(
            engine, _SnapshotCancelled(place_to=WorkerId(worker)), clock
        )(community_id=community, server_id=server_id)

    # The assignment is HELD: observed=stopped is committed before the snapshot, but
    # the deferred clear is deliberately SKIPPED on cancellation (the upload is live).
    after_stop = await _load(engine, server_id)
    assert after_stop is not None
    assert after_stop.desired_state is DesiredState.STOPPED
    assert after_stop.observed_state is ObservedState.STOPPED
    assert after_stop.assigned_worker_id == WorkerId(worker)

    # The owning worker's terminal StatusChange(stopped) arrives via the real sink;
    # it must KEEP the assignment (the sink no longer unassigns, bug 1).
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopped",
        observed_at=clock.now(),
    )
    converged = await _load(engine, server_id)
    assert converged is not None
    assert converged.assigned_worker_id == WorkerId(worker)

    # The reconciler's stale-stop arm recovers the wedge once grace lapses.
    await _reconciler_tick(engine, FakeControlPlane(), clock)
    recovered = await _load(engine, server_id)
    assert recovered is not None
    assert recovered.assigned_worker_id is None

    # The next start re-places against the now-unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


# --- Chain 4 (extra): disconnect marks unknown, stickiness holds (issue #206)


async def test_disconnect_marks_unknown_then_stop_then_start(
    engine: AsyncEngine,
) -> None:
    """start -> worker disconnect (mark unknown via real sink) -> stop -> start.

    The cheap extra chain from the issue body. A worker disconnect marks the row's
    observed state UNKNOWN but must KEEP the assignment (stickiness invariant, issue
    #206): only a confirmed stop unassigns. The operator then stops the server
    (graceful success path, which unassigns) and starts it again.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    # The worker disconnects: the sink marks its servers unknown but keeps the
    # assignment (stickiness). The row is now (running, unknown, worker).
    await _sink(engine, clock).mark_worker_servers_unknown(worker_id=str(worker))
    after_disconnect = await _load(engine, server_id)
    assert after_disconnect is not None
    assert after_disconnect.observed_state is ObservedState.UNKNOWN
    assert after_disconnect.assigned_worker_id == WorkerId(worker)

    # The operator stops it. A graceful success confirms the process is gone, so the
    # assignment clears (issue #206) and observed converges to stopped.
    stopped = await _stop_server_use_case(engine, FakeControlPlane(), clock)(
        community_id=community, server_id=server_id
    )
    assert stopped.assigned_worker_id is None
    assert stopped.observed_state is ObservedState.STOPPED

    # Start succeeds against the unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


# --- Chain 5: stopped/unknown/assigned wedge recovery (issue #1599) --------


async def test_api_restart_mid_stop_wedge_recovered_by_reconciler(
    engine: AsyncEngine,
) -> None:
    """start -> stop dispatched (desired=stopped committed, observed=stopping) ->
    API restart (reset_unverifiable maps stopping->unknown) -> reconciler tick
    (redispatch_stop to connected worker) -> start succeeds.

    Wedge path 1 from issue #1599: the stop was dispatched and the worker began
    stopping, but the API restarted before the confirmed-stop unassign ran.
    Startup's reset_unverifiable_observed_states maps STOPPING->unknown, leaving
    (stopped, unknown, assigned). The reconciler routes this to redispatch_stop
    (worker connected), which converges the row and clears the assignment.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    # The operator stops; the Worker is mid-stop (STOPPING). Simulate by stopping
    # with a successful dispatch (desired=stopped committed, observed converges to
    # stopped). But we need to leave the row in the wedge state, so instead we'll
    # stop and then simulate the API restart mapping. Do a stop that leaves the
    # assignment held (snapshot timeout path).
    class _SnapshotTimeout(FakeControlPlane):
        async def snapshot(self, **kwargs: object) -> CommandOutcome:
            raise WorkerUnavailableError("timeout", upload_may_be_live=True)

    await _stop_server_use_case(
        engine, _SnapshotTimeout(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    # After a graceful stop whose snapshot timed out: (stopped, stopped, assigned).
    # Now simulate an API restart that maps the observed state to unknown — the
    # real scenario is STOPPING->unknown but here we drive the wedge state directly
    # via reset_unverifiable. Since the row is at observed=stopped (terminal), we
    # directly update it to unknown to model the race condition.
    factory = create_session_factory(engine)
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        row = await uow.servers.get_by_id(server_id)
        assert row is not None
        # Directly record observed=unknown to simulate the wedge.
        await uow.servers.record_observed_state(
            server_id,
            observed_state=ObservedState.UNKNOWN,
            observed_at=clock.now(),
        )
        await uow.commit()

    wedged = await _load(engine, server_id)
    assert wedged is not None
    assert wedged.desired_state is DesiredState.STOPPED
    assert wedged.observed_state is ObservedState.UNKNOWN
    assert wedged.assigned_worker_id == WorkerId(worker)

    # The reconciler tick: worker connected -> redispatch_stop. The worker's
    # SERVER_NOT_FOUND means the process already exited (the original stop
    # completed worker-side).
    await _reconciler_tick(
        engine,
        FakeControlPlane(
            outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
        ),
        clock,
    )
    recovered = await _load(engine, server_id)
    assert recovered is not None
    assert recovered.assigned_worker_id is None
    assert recovered.observed_state is ObservedState.STOPPED

    # The next start re-places against the now-unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


async def test_worker_disconnect_mid_stop_wedge_recovered_by_reconciler(
    engine: AsyncEngine,
) -> None:
    """start -> stop dispatched -> worker disconnects mid-stop
    (mark_worker_servers_unknown sets unknown without unassigning) -> reconciler
    tick (worker disconnected -> clear_stale_assignment) -> start succeeds.

    Wedge path 2 from issue #1599: the stop was dispatched but the worker
    disconnected before the confirmed-stop unassign ran. mark_worker_servers_unknown
    sets observed=unknown without clearing the assignment, leaving (stopped, unknown,
    assigned). The reconciler routes this to clear_stale_assignment (worker
    disconnected), which clears the assignment so a later start can re-place.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    # The stop is dispatched and the desired=stopped intent commits. Use a snapshot
    # timeout to leave the assignment held (the normal path for this wedge creation).
    class _SnapshotTimeout(FakeControlPlane):
        async def snapshot(self, **kwargs: object) -> CommandOutcome:
            raise WorkerUnavailableError("timeout", upload_may_be_live=True)

    await _stop_server_use_case(
        engine, _SnapshotTimeout(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    # Now the worker disconnects: mark_worker_servers_unknown sets observed=unknown.
    await _sink(engine, clock).mark_worker_servers_unknown(worker_id=str(worker))

    wedged = await _load(engine, server_id)
    assert wedged is not None
    assert wedged.desired_state is DesiredState.STOPPED
    assert wedged.observed_state is ObservedState.UNKNOWN
    assert wedged.assigned_worker_id == WorkerId(worker)

    # The reconciler tick with the worker DISCONNECTED -> clear_stale_assignment.
    await _reconciler_tick(
        engine, FakeControlPlane(connected={WorkerId(worker): False}), clock
    )
    recovered = await _load(engine, server_id)
    assert recovered is not None
    assert recovered.assigned_worker_id is None

    # The next start re-places against the now-unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


async def test_worker_boot_stopped_report_converges_a_mid_stop_unknown_row(
    engine: AsyncEngine,
) -> None:
    """start -> stop handed off mid-shutdown (stopped, unknown, assigned) -> the
    restarted Worker's boot sweep removed the exited container and its first resync
    reports STOPPED (real sink) -> (stopped, stopped, assigned) -> the existing
    stale-stop arm releases the assignment.

    Issue #3486. The report is an ordinary StatusChange from the assigned Worker, so
    the row leaves ``unknown`` at once instead of at the reconciler's slow path. The
    release stays with the reconciler's convergence path; the sink never unassigns.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    class _SnapshotTimeout(FakeControlPlane):
        async def snapshot(self, **kwargs: object) -> CommandOutcome:
            raise WorkerUnavailableError("timeout", upload_may_be_live=True)

    await _stop_server_use_case(
        engine, _SnapshotTimeout(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    sink = _sink(engine, clock)
    await sink.mark_worker_servers_unknown(worker_id=str(worker))
    wedged = await _load(engine, server_id)
    assert wedged is not None
    assert (wedged.desired_state, wedged.observed_state) == (
        DesiredState.STOPPED,
        ObservedState.UNKNOWN,
    )

    applied = await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopped",
        observed_at=clock.now(),
    )
    assert applied is True
    reported = await _load(engine, server_id)
    assert reported is not None
    assert reported.observed_state is ObservedState.STOPPED
    assert reported.assigned_worker_id == WorkerId(worker)

    reconcile_cp = FakeControlPlane(connected={WorkerId(worker): True})
    await _reconciler_tick(engine, reconcile_cp, clock)
    assert [kind for kind, _, _ in reconcile_cp.dispatched] == ["snapshot"]
    released = await _load(engine, server_id)
    assert released is not None
    assert released.observed_state is ObservedState.STOPPED
    assert released.assigned_worker_id is None


# --- Chain 6: stopped/crashed/assigned wedge recovery (issue #2439) --------


async def test_failed_stop_then_process_crashes_wedge_recovered_by_reconciler(
    engine: AsyncEngine,
) -> None:
    """start -> stop whose dispatch FAILS (desired=stopped stands, still assigned)
    -> the process then dies on its own and the worker reports crashed via the REAL
    sink -> reconciler tick releases the assignment -> start succeeds.

    Issue #2439. The failed stop leaves (stopped, running, assigned), which IS
    reconcilable — but the process dies before the reconciler's grace window
    elapses, so the row moves to (stopped, crashed, assigned) instead. Before the
    fix that triple matched no arm of ``list_reconcilable``: the reconciler never
    touched it, the assignment was never released, and every subsequent start 409'd
    on the unassigned-only CAS forever. ``is_at_rest()`` is true for the row, so
    nothing else flagged it either. The recovery is the release half of the stop
    path: the final snapshot the crash never got, then the unassign.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )

    # The operator stops; the dispatch fails. StopServer deliberately does NOT
    # compensate (issue #2435), so desired=stopped stands and the row is left
    # (stopped, running, assigned) for the reconciler.
    failing_cp = FakeControlPlane(place_to=WorkerId(worker), unavailable_kinds={"stop"})
    with pytest.raises(WorkerUnavailableError):
        await _stop_server_use_case(engine, failing_cp, clock)(
            community_id=community, server_id=server_id
        )

    # Before the grace window elapses the process dies on its own; the owning
    # worker's StatusChange(crashed) lands through the real sink.
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="crashed",
        observed_at=clock.now(),
    )
    wedged = await _load(engine, server_id)
    assert wedged is not None
    assert wedged.desired_state is DesiredState.STOPPED
    assert wedged.observed_state is ObservedState.CRASHED
    assert wedged.assigned_worker_id == WorkerId(worker)
    # The row looks healthy to every gated operation, yet a start cannot proceed:
    # the unassigned-only CAS 409s against the stale assignment.
    assert wedged.is_at_rest()
    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server_use_case(
            engine, FakeControlPlane(place_to=WorkerId(worker)), clock
        )(community_id=community, server_id=server_id)

    # The reconciler recovers it: final snapshot (the worker is connected and still
    # holds the crash-window working set in its retained scratch), then unassign.
    recovery_cp = FakeControlPlane()
    await _reconciler_tick(engine, recovery_cp, clock)
    assert [kind for kind, _, _ in recovery_cp.dispatched] == ["snapshot"]
    recovered = await _load(engine, server_id)
    assert recovered is not None
    assert recovered.assigned_worker_id is None
    # The crash is left standing as the truth about how the process ended.
    assert recovered.observed_state is ObservedState.CRASHED

    # The next start re-places against the now-unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


async def test_crash_then_operator_stop_snapshots_and_leaves_the_same_shape(
    engine: AsyncEngine,
) -> None:
    """start -> crash -> the OPERATOR stops it -> same release, same terminal row.

    Issue #2448, the operator-stop variant of the chain above. The Worker forgot the
    crashed instance (``forgetIf``), so its handleStop answers SERVER_NOT_FOUND —
    the ordinary answer whenever someone stops an already-crashed server. That
    release must land where the reconciler's arm lands: the crash-window working set
    captured by a final snapshot BEFORE the assignment is freed, and ``crashed``
    still standing as why the server is down.

    Before this the two disagreed on both halves — the direct stop discarded the
    retained scratch and rewrote ``crashed`` to ``stopped`` — so which path reached
    the row first decided whether the world survived and whether the operator saw a
    crash or a clean shutdown.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    # The process dies on its own; the owning worker reports it through the REAL
    # sink, which keeps the assignment under desired=running.
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="crashed",
        observed_at=clock.now(),
    )

    stop_cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    stopped = await _stop_server_use_case(engine, stop_cp, clock)(
        community_id=community, server_id=server_id
    )

    # The crash-window working set is captured BEFORE the release, not discarded.
    assert [kind for kind, _, _ in stop_cp.dispatched] == ["stop", "snapshot"]
    assert stopped.desired_state is DesiredState.STOPPED
    assert stopped.assigned_worker_id is None
    released = await _load(engine, server_id)
    assert released is not None
    assert released.assigned_worker_id is None
    # The identical terminal shape the reconciler's crashed arm leaves (chain above):
    # (stopped, crashed, unassigned) — at rest, startable, claimed by no arm.
    assert released.observed_state is ObservedState.CRASHED
    assert released.is_at_rest()

    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.assigned_worker_id == WorkerId(next_worker)


async def test_crash_under_running_intent_is_restarted_by_the_reconciler(
    engine: AsyncEngine,
) -> None:
    """start -> killed from outside (crashed) -> start 409s -> reconciler restarts.

    Issue #3387. A server whose process exits while ``desired=running`` (a crash,
    or a ``docker kill``, which the Worker cannot tell apart) is a divergence the
    reconciler closes by re-dispatching the start to the same Worker. Until it does,
    a user start is refused: the intent already is running.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="crashed",
        observed_at=clock.now(),
    )

    with pytest.raises(InvalidLifecycleTransitionError):
        await _start_server_use_case(
            engine, FakeControlPlane(place_to=WorkerId(uuid.uuid4())), clock
        )(community_id=community, server_id=server_id)

    # Zero graces and no held inventory: this pins only that the restart is
    # dispatched. Which grace it waits, and whether it hydrates, is pinned by the
    # timed scenarios below.
    reconcile_cp = FakeControlPlane()
    await _reconciler_tick(engine, reconcile_cp, clock)
    assert reconcile_cp.dispatched == [
        ("hydrate", WorkerId(worker), server_id),
        ("start", WorkerId(worker), server_id),
    ]
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )
    healed = await _load(engine, server_id)
    assert healed is not None
    assert healed.desired_state is DesiredState.RUNNING
    assert healed.observed_state is ObservedState.RUNNING
    assert healed.assigned_worker_id == WorkerId(worker)


async def test_stop_after_crash_and_scratch_gc_leaves_stopped_crashed(
    engine: AsyncEngine,
) -> None:
    """start -> crash -> periodic capture GC'd the scratch -> operator stop.

    Issue #3387, observation from the PR #3391 verification: the stop leaves
    ``(stopped, crashed)`` and never ``(stopped, stopped)``. That is the documented
    terminal shape (issue #2448): the Worker reports nothing for an instance it
    already forgot, and ``crashed`` stays as why the server is down. The final
    snapshot meets an empty scratch (``working_set_absent``) and the row is still
    released, at rest and startable.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="crashed",
        observed_at=clock.now(),
    )

    stop_cp = FakeControlPlane(
        outcomes={
            "stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
            "snapshot": CommandOutcome(
                status=worker_status("SnapshotTrigger", "working_set_absent"),
                message=worker_message("working_set_absent.snapshot"),
            ),
        }
    )
    await _stop_server_use_case(engine, stop_cp, clock)(
        community_id=community, server_id=server_id
    )

    released = await _load(engine, server_id)
    assert released is not None
    assert released.desired_state is DesiredState.STOPPED
    assert released.observed_state is ObservedState.CRASHED
    assert released.assigned_worker_id is None
    assert released.is_at_rest()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(uuid.uuid4())), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING


async def test_worker_restart_that_swept_the_orphan_is_restarted_by_the_reconciler(
    engine: AsyncEngine,
) -> None:
    """running -> Worker killed (unknown) -> Worker back, orphan swept -> restart.

    Issue #3394. The disconnect writes ``unknown`` and keeps the assignment. Here
    the restarted Worker reports nothing for the server (since #3514 it reports
    stopped for an orphan its boot sweep removed; that case is
    ``test_current_held_scratch_restarts_command_only_after_the_held_grace``), so
    the row stays ``(running, unknown)`` until the reconciler, seeing the Worker
    connected again, re-dispatches the start to it.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    sink = _sink(engine, clock)
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )
    await sink.mark_worker_servers_unknown(worker_id=str(worker))

    # The Worker re-registered (connected again) without a report for the server.
    # Zero graces and no held inventory, as above: the timed scenarios below pin
    # the grace and the hydrate decision.
    reconcile_cp = FakeControlPlane(connected={WorkerId(worker): True})
    await _reconciler_tick(engine, reconcile_cp, clock)
    assert [kind for kind, _, _ in reconcile_cp.dispatched] == ["hydrate", "start"]
    assert {wid for _, wid, _ in reconcile_cp.dispatched} == {WorkerId(worker)}
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )
    healed = await _load(engine, server_id)
    assert healed is not None
    assert healed.observed_state is ObservedState.RUNNING
    assert healed.assigned_worker_id == WorkerId(worker)


@pytest.mark.parametrize(
    ("reason", "restarted"),
    [
        ("forge_install_out_of_memory", False),
        ("forge_install_java_incompatible", False),
        ("forge_install_failed", True),
        ("", True),
    ],
    ids=["out-of-memory", "java-incompatible", "install-failed", "unclassified"],
)
async def test_crash_survives_a_worker_disconnect_and_reconnect(
    engine: AsyncEngine, reason: str, restarted: bool
) -> None:
    """start -> crashed -> Worker disconnects -> reconnects -> reconciler tick.

    Issue #3885. The disconnect keeps the crash and its reason: the Worker has
    already forgotten the crashed instance, so it reports nothing for it on
    reconnect, and the row reads as it did before. A crash the Worker does not
    retry stays held; any other crash is restarted on the same Worker, as it
    would have been without the disconnect.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    sink = _sink(engine, clock)
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="crashed",
        detail="the installer failed",
        reason=reason,
        observed_at=clock.now(),
    )
    crashed = await _load(engine, server_id)
    assert crashed is not None

    await sink.mark_worker_servers_unknown(worker_id=str(worker))
    after_disconnect = await _load(engine, server_id)
    assert after_disconnect is not None
    assert (
        after_disconnect.observed_state,
        after_disconnect.observed_at,
        after_disconnect.crash_reason,
        after_disconnect.crash_detail,
        after_disconnect.assigned_worker_id,
    ) == (
        ObservedState.CRASHED,
        crashed.observed_at,
        crashed.crash_reason,
        "the installer failed",
        WorkerId(worker),
    )
    assert after_disconnect.crash_not_restarted() is not restarted

    # While the Worker is away the reconnect owns the server: nothing is sent.
    away = FakeControlPlane(connected={WorkerId(worker): False})
    await _reconciler_tick(engine, away, clock)
    assert away.dispatched == []

    # The Worker is back and reports nothing for the forgotten instance.
    back = FakeControlPlane(connected={WorkerId(worker): True})
    await _reconciler_tick(engine, back, clock)
    if not restarted:
        assert back.dispatched == []
        held = await _load(engine, server_id)
        assert held is not None
        assert held.observed_state is ObservedState.CRASHED
        assert held.crash_not_restarted()
        return
    assert back.dispatched == [
        ("hydrate", WorkerId(worker), server_id),
        ("start", WorkerId(worker), server_id),
    ]
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )
    healed = await _load(engine, server_id)
    assert healed is not None
    assert (healed.observed_state, healed.crash_reason, healed.crash_detail) == (
        ObservedState.RUNNING,
        None,
        None,
    )
    assert healed.assigned_worker_id == WorkerId(worker)


# --- Timed: which grace a crashed / orphan-swept restart waits (#3387) -----

# The stock graces (CONFIGURATION.md Section 5.6).
_STOCK_GRACE = 660
_STOCK_HELD_GRACE = 90


async def _go_down(
    engine: AsyncEngine,
    clock: _AdvancingClock,
    server_id: ServerId,
    worker: WorkerId,
    how: str,
) -> dt.datetime:
    """Report the server running, then take it down; return the divergence instant.

    ``crashed``: the process exited (crash or ``docker kill``). ``unknown``: the
    Worker's session dropped (it was killed), and its restart reports nothing for
    the server. ``stopped``: the restarted Worker's boot sweep stopped the orphan
    and its first resync reports it stopped (issue #3514).
    """

    sink = _sink(engine, clock)
    await sink.record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker.value),
        state="running",
        observed_at=clock.now(),
    )
    if how in ("crashed", "stopped"):
        await sink.record_observed_state(
            server_id=str(server_id.value),
            worker_id=str(worker.value),
            state=how,
            observed_at=clock.now(),
        )
    else:
        await sink.mark_worker_servers_unknown(worker_id=str(worker.value))
    row = await _load(engine, server_id)
    assert row is not None
    assert row.observed_at is not None
    return max(row.updated_at, row.observed_at)


async def _timed_tick(
    engine: AsyncEngine,
    cp: FakeControlPlane,
    clock: _AdvancingClock,
    store: _StoreGeneration,
    at: dt.datetime,
) -> None:
    clock.set(at)
    await _reconciler_tick(
        engine,
        cp,
        clock,
        grace_seconds=_STOCK_GRACE,
        held_start_grace_seconds=_STOCK_HELD_GRACE,
        store_generation=store,
    )


@pytest.mark.parametrize("how", ["crashed", "unknown", "stopped"])
async def test_current_held_scratch_restarts_command_only_after_the_held_grace(
    engine: AsyncEngine, how: str
) -> None:
    """A Worker that still holds a current working set restarts it after 90 s.

    The reconciler won the race with the periodic snapshot (stock interval
    3600 s), or the Worker came back advertising its scratch at the store
    generation. Either way the restart reuses that scratch without a hydrate.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    store = _StoreGeneration(2)
    cp = FakeControlPlane(place_to=worker, held={(worker, server.id): 2})
    await _start_server_use_case(engine, cp, clock, store)(
        community_id=server.community_id, server_id=server.id
    )
    since = await _go_down(engine, clock, server.id, worker, how)
    cp.dispatched.clear()

    await _timed_tick(
        engine, cp, clock, store, since + dt.timedelta(seconds=_STOCK_HELD_GRACE - 1)
    )
    assert cp.dispatched == []
    await _timed_tick(
        engine, cp, clock, store, since + dt.timedelta(seconds=_STOCK_HELD_GRACE)
    )
    assert cp.dispatched == [("start", worker, server.id)]


@pytest.mark.parametrize(
    "held",
    [None, 0, 1],
    ids=["absent", "torn-boot-generation-0", "stale"],
)
async def test_reconnect_without_a_current_scratch_waits_the_full_grace(
    engine: AsyncEngine, held: int | None
) -> None:
    """A Worker back without a current scratch is restarted after 660 s, hydrated.

    Issue #3394's shape when the scratch cannot be reused: the re-registration
    advertises nothing for the server, a stale generation, or generation 0 (the
    boot check judged the scratch torn), all below the store generation.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    store = _StoreGeneration(2)
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=worker), clock, store
    )(community_id=server.community_id, server_id=server.id)
    since = await _go_down(engine, clock, server.id, worker, "unknown")
    # The re-registration replaces the Worker's held inventory with what it
    # advertises now.
    registered = FakeControlPlane(
        held={} if held is None else {(worker, server.id): held}
    )

    await _timed_tick(
        engine, registered, clock, store, since + dt.timedelta(seconds=_STOCK_GRACE - 1)
    )
    assert registered.dispatched == []
    await _timed_tick(
        engine, registered, clock, store, since + dt.timedelta(seconds=_STOCK_GRACE)
    )
    assert registered.dispatched == [
        ("hydrate", worker, server.id),
        ("start", worker, server.id),
    ]


async def test_crash_time_snapshot_that_wins_the_race_moves_to_the_full_grace(
    engine: AsyncEngine,
) -> None:
    """crash -> periodic snapshot publishes first -> restart waits 660 s, hydrated.

    The sequence seen in the #3384 verification (short snapshot interval). The
    capture publishes (store generation 2 -> 3) and the Worker drops the scratch
    without declaring a held generation, so the held entry goes stale and the
    held grace no longer applies.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    store = _StoreGeneration(2)
    cp = _PublishingControlPlane(store, place_to=worker, held={(worker, server.id): 2})
    await _start_server_use_case(engine, cp, clock, store)(
        community_id=server.community_id, server_id=server.id
    )
    scheduler = RunSnapshotCadenceTick(
        uow=ServersUnitOfWork(create_session_factory(engine)),
        make_uow=lambda: ServersUnitOfWork(create_session_factory(engine)),
        control_plane=cp,
        clock=clock,
        default_interval_seconds=300,
        min_interval_seconds=300,
    )
    await scheduler.tick()  # first sight: due within the 30 s jitter
    since = await _go_down(engine, clock, server.id, worker, "crashed")
    cp.dispatched.clear()

    clock.set(since + dt.timedelta(seconds=60))
    await scheduler.tick()
    assert cp.dispatched == [("snapshot", worker, server.id)]
    assert store.generation == 3

    await _timed_tick(
        engine, cp, clock, store, since + dt.timedelta(seconds=_STOCK_HELD_GRACE)
    )
    await _timed_tick(
        engine, cp, clock, store, since + dt.timedelta(seconds=_STOCK_GRACE - 1)
    )
    assert cp.dispatched == [("snapshot", worker, server.id)]
    await _timed_tick(
        engine, cp, clock, store, since + dt.timedelta(seconds=_STOCK_GRACE)
    )
    assert cp.dispatched == [
        ("snapshot", worker, server.id),
        ("hydrate", worker, server.id),
        ("start", worker, server.id),
    ]


@pytest.mark.parametrize("back", [True, False], ids=["worker-back", "worker-away"])
async def test_crash_under_a_stop_intent_waits_a_full_grace_from_a_disconnect(
    engine: AsyncEngine, back: bool
) -> None:
    """failed stop -> crashed -> Worker disconnects -> released after a full grace.

    Issue #3885. The disconnect keeps the crash of a server whose intent is
    already stopped, and moves its ``observed_at`` to the disconnect. Its release
    therefore waits a full grace from the disconnect, not from the crash: a Worker
    back within it gets the final snapshot first, and one still away then is
    released without it.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    store = _StoreGeneration(0)
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=worker), clock, store
    )(community_id=server.community_id, server_id=server.id)
    sink = _sink(engine, clock)
    await sink.record_observed_state(
        server_id=str(server.id.value),
        worker_id=str(worker.value),
        state="running",
        observed_at=clock.now(),
    )
    with pytest.raises(WorkerUnavailableError):
        await _stop_server_use_case(
            engine, FakeControlPlane(place_to=worker, unavailable_kinds={"stop"}), clock
        )(community_id=server.community_id, server_id=server.id)
    await sink.record_observed_state(
        server_id=str(server.id.value),
        worker_id=str(worker.value),
        state="crashed",
        detail="the server process exited",
        observed_at=clock.now(),
    )
    crashed = await _load(engine, server.id)
    assert crashed is not None
    assert crashed.observed_at is not None
    assert crashed.desired_state is DesiredState.STOPPED

    clock.set(crashed.observed_at + dt.timedelta(seconds=_STOCK_GRACE - 60))
    await sink.mark_worker_servers_unknown(worker_id=str(worker.value))
    after = await _load(engine, server.id)
    assert after is not None
    assert after.observed_at is not None
    assert (after.observed_state, after.crash_detail, after.assigned_worker_id) == (
        ObservedState.CRASHED,
        "the server process exited",
        worker,
    )
    disconnected_at = after.observed_at
    assert disconnected_at > crashed.observed_at

    # The crash's own grace has lapsed, the disconnect's has not.
    away = FakeControlPlane(connected={worker: False})
    await _timed_tick(
        engine,
        away,
        clock,
        store,
        crashed.observed_at + dt.timedelta(seconds=_STOCK_GRACE),
    )
    held = await _load(engine, server.id)
    assert held is not None
    assert held.assigned_worker_id == worker
    assert away.dispatched == []

    cp = FakeControlPlane(connected={worker: back})
    await _timed_tick(
        engine, cp, clock, store, disconnected_at + dt.timedelta(seconds=_STOCK_GRACE)
    )
    assert cp.dispatched == ([("snapshot", worker, server.id)] if back else [])
    released = await _load(engine, server.id)
    assert released is not None
    assert (
        released.observed_state,
        released.crash_detail,
        released.assigned_worker_id,
    ) == (ObservedState.CRASHED, "the server process exited", None)


# --- Reconnect resync of an id held only as a reservation (issue #3302) ----

# stop_timeout_seconds + command_timeout_seconds at stock values.
_STOCK_RESTART_BUDGET = 630


async def _reconnect_mid(
    engine: AsyncEngine,
    clock: _AdvancingClock,
    server: Server,
    worker: WorkerId,
    cp: FakeControlPlane,
    verb: str,
    leg: ObservedState,
) -> Server:
    """Drop the session mid-``verb``, then land the reconnect resync's ``leg``.

    The ``verb`` dispatch never answers: the Worker carries the command on
    detached from the dropped stream, holding the id only as a reservation, which
    its reconnect resync reports at the command's leg. Returns the row the resync
    left behind.
    """

    sink = _sink(engine, clock)
    if verb != "start":
        await _start_server_use_case(engine, cp, clock)(
            community_id=server.community_id, server_id=server.id
        )
        await sink.record_observed_state(
            server_id=str(server.id.value),
            worker_id=str(worker.value),
            state="running",
            observed_at=clock.now(),
        )
    dropping = FakeControlPlane(place_to=worker, unavailable_kinds={verb})
    use_case: StartServer | StopServer | RestartServer
    if verb == "start":
        use_case = _start_server_use_case(engine, dropping, clock)
    elif verb == "stop":
        use_case = _stop_server_use_case(engine, dropping, clock)
    else:
        use_case = _restart_server_use_case(engine, dropping, clock)
    with pytest.raises(WorkerUnavailableError):
        await use_case(community_id=server.community_id, server_id=server.id)
    await sink.mark_worker_servers_unknown(worker_id=str(worker.value))
    interrupted = await _load(engine, server.id)
    assert interrupted is not None
    assert interrupted.observed_state is ObservedState.UNKNOWN

    applied = await sink.record_observed_state(
        server_id=str(server.id.value),
        worker_id=str(worker.value),
        state=leg.value,
        observed_at=clock.now(),
    )
    assert applied is True
    row = await _load(engine, server.id)
    assert row is not None
    return row


@pytest.mark.parametrize(
    ("verb", "desired", "leg"),
    [
        ("restart", DesiredState.RUNNING, ObservedState.STOPPING),
        ("stop", DesiredState.STOPPED, ObservedState.STOPPING),
        ("start", DesiredState.RUNNING, ObservedState.STARTING),
    ],
)
async def test_reconnect_resync_of_a_reserved_id_moves_the_row_out_of_unknown(
    engine: AsyncEngine, verb: str, desired: DesiredState, leg: ObservedState
) -> None:
    """session drops mid-command (unknown) -> resync reports the leg -> row at it.

    Issue #3302. The Worker holds the id only as a reservation while the command
    finishes detached; its resync reports ``stopping`` for a stop or a restart's
    stop leg and ``starting`` for a start not yet launched. The report is an
    ordinary StatusChange from the assigned Worker, so the row leaves the
    ``unknown`` the disconnect wrote at once and keeps its intent and assignment.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())

    row = await _reconnect_mid(
        engine, clock, server, worker, FakeControlPlane(place_to=worker), verb, leg
    )

    assert (row.desired_state, row.observed_state, row.assigned_worker_id) == (
        desired,
        leg,
        worker,
    )


@pytest.mark.parametrize("verb", ["start", "restart"])
async def test_launch_that_fails_after_a_starting_resync_is_redispatched(
    engine: AsyncEngine, verb: str
) -> None:
    """resync reports starting -> the launch fails -> Worker reports stopped ->
    the reconciler redispatches the start.

    Issue #3302. ``(running, starting)`` is never selected by the reconciler, so
    without the Worker's corrective ``stopped`` the row would stay there for
    good: its failed launch emits nothing else, and the command result went to
    the session that dropped. For a restart the leg reported is its relaunch,
    and its stop leg's ``stopped`` went out on the old session.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    stranded = await _reconnect_mid(
        engine,
        clock,
        server,
        worker,
        FakeControlPlane(place_to=worker),
        verb,
        ObservedState.STARTING,
    )
    assert stranded.observed_state is ObservedState.STARTING
    reconcile_cp = FakeControlPlane(connected={worker: True})
    await _reconciler_tick(engine, reconcile_cp, clock)
    assert reconcile_cp.dispatched == []

    applied = await _sink(engine, clock).record_observed_state(
        server_id=str(server.id.value),
        worker_id=str(worker.value),
        state="stopped",
        observed_at=clock.now(),
    )
    assert applied is True
    row = await _load(engine, server.id)
    assert row is not None
    assert (row.desired_state, row.observed_state, row.assigned_worker_id) == (
        DesiredState.RUNNING,
        ObservedState.STOPPED,
        worker,
    )
    await _reconciler_tick(engine, reconcile_cp, clock)
    assert [kind for kind, _, _ in reconcile_cp.dispatched][-1] == "start"
    assert {wid for _, wid, _ in reconcile_cp.dispatched} == {worker}


@pytest.mark.parametrize(
    ("verb", "desired", "leg", "terminal"),
    [
        ("stop", DesiredState.STOPPED, ObservedState.STOPPING, ObservedState.STOPPED),
        ("start", DesiredState.RUNNING, ObservedState.STARTING, ObservedState.RUNNING),
    ],
)
async def test_command_that_ends_around_the_resync_leaves_the_row_at_its_end(
    engine: AsyncEngine,
    verb: str,
    desired: DesiredState,
    leg: ObservedState,
    terminal: ObservedState,
) -> None:
    """resync reports the leg -> the command ends -> row at the command's end.

    Issue #3587. Pins the API's unchanged side: it applies reports in arrival
    order, each stamped on receipt. The Worker queues its resync report before
    any event that supersedes it, so the command's own report is the last one
    and the row ends at the true state.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    await _reconnect_mid(
        engine, clock, server, worker, FakeControlPlane(place_to=worker), verb, leg
    )

    applied = await _sink(engine, clock).record_observed_state(
        server_id=str(server.id.value),
        worker_id=str(worker.value),
        state=terminal.value,
        observed_at=clock.now(),
    )
    assert applied is True
    row = await _load(engine, server.id)
    assert row is not None
    assert (row.desired_state, row.observed_state, row.assigned_worker_id) == (
        desired,
        terminal,
        worker,
    )


async def test_restart_stop_leg_reported_on_reconnect_is_held_back_for_the_budget(
    engine: AsyncEngine,
) -> None:
    """restart's stop leg -> session drops -> resync stopping -> no start until
    the restart budget lapses.

    Issue #3302 with #3209's stand-back. Left at ``unknown`` the row is
    re-dispatched a start after the 90 s held grace
    (``test_current_held_scratch_restarts_command_only_after_the_held_grace``),
    which the Worker's reservation refuses BUSY each tick. Reported ``stopping``,
    it reads as the restart's stop leg and waits the budget out.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    store = _StoreGeneration(2)
    cp = FakeControlPlane(place_to=worker, held={(worker, server.id): 2})
    row = await _reconnect_mid(
        engine, clock, server, worker, cp, "restart", ObservedState.STOPPING
    )
    assert row.observed_at is not None
    since = max(row.updated_at, row.observed_at)
    cp.dispatched.clear()

    for elapsed in (_STOCK_HELD_GRACE, _STOCK_RESTART_BUDGET - 1):
        clock.set(since + dt.timedelta(seconds=elapsed))
        await _reconciler_tick(
            engine,
            cp,
            clock,
            grace_seconds=_STOCK_GRACE,
            held_start_grace_seconds=_STOCK_HELD_GRACE,
            restart_timeout_seconds=_STOCK_RESTART_BUDGET,
            store_generation=store,
        )
        assert cp.dispatched == [], elapsed
    clock.set(since + dt.timedelta(seconds=_STOCK_RESTART_BUDGET))
    await _reconciler_tick(
        engine,
        cp,
        clock,
        grace_seconds=_STOCK_GRACE,
        held_start_grace_seconds=_STOCK_HELD_GRACE,
        restart_timeout_seconds=_STOCK_RESTART_BUDGET,
        store_generation=store,
    )
    assert cp.dispatched == [("start", worker, server.id)]


# --- Chain 7: stopped/stopping/assigned wedge recovery (issue #2452) -------


async def test_failed_stop_left_at_stopping_recovered_by_reconciler(
    engine: AsyncEngine,
) -> None:
    """start -> stop whose dispatch FAILS -> the worker's StatusChange(stopping),
    emitted on entry to its Stop, is the LAST report -> reconciler tick redispatches
    the stop -> start succeeds.

    Issue #2452. The worker emits ``stopping`` when its ``Stop`` begins, and both
    of its failure paths restore the pre-stop state WITHOUT emitting, so no terminal
    report ever follows a stop that failed after that emission. The row is left at
    (stopped, stopping, assigned), which before the fix matched no arm of
    ``list_reconcilable``. Nor could an operator escape it then: ``StopServer`` and
    ``RestartServer`` refused (desired is already stopped), ``StartServer`` 409s on
    the unassigned-only CAS, and ``is_at_rest()`` is false so every file/backup
    operation 409s "unsettled". The recovery is a real retry of the stop — which,
    since issue #3491, an operator ``StopServer`` also runs at once instead of
    waiting for the reconciler's grace.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )

    # The operator stops; the dispatch fails. StopServer deliberately does NOT
    # compensate (issue #2435), so desired=stopped stands and the row keeps its
    # assignment.
    failing_cp = FakeControlPlane(place_to=WorkerId(worker), unavailable_kinds={"stop"})
    with pytest.raises(WorkerUnavailableError):
        await _stop_server_use_case(engine, failing_cp, clock)(
            community_id=community, server_id=server_id
        )

    # The worker had already emitted stopping on entry to its Stop; its failure
    # paths restore the prior state without emitting, so this report is the last
    # one the API will ever see for that stop.
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopping",
        observed_at=clock.now(),
    )
    wedged = await _load(engine, server_id)
    assert wedged is not None
    assert wedged.desired_state is DesiredState.STOPPED
    assert wedged.observed_state is ObservedState.STOPPING
    assert wedged.assigned_worker_id == WorkerId(worker)
    # No operator action escapes: the row is not at rest, so every gated operation
    # 409s "unsettled", and a start cannot re-place against the stale assignment.
    assert not wedged.is_at_rest()
    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server_use_case(
            engine, FakeControlPlane(place_to=WorkerId(worker)), clock
        )(community_id=community, server_id=server_id)

    # The row IS a reconciler candidate (the arm this issue adds).
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        candidates = await uow.servers.list_reconcilable()
    assert [candidate.id for candidate in candidates] == [server_id]

    # The reconciler retries the stop for real against the connected worker, then
    # takes the final snapshot and releases the assignment.
    recovery_cp = FakeControlPlane()
    await _reconciler_tick(engine, recovery_cp, clock)
    assert [kind for kind, _, _ in recovery_cp.dispatched] == ["stop", "snapshot"]
    recovered = await _load(engine, server_id)
    assert recovered is not None
    assert recovered.observed_state is ObservedState.STOPPED
    assert recovered.assigned_worker_id is None

    # The next start re-places against the now-unassigned row.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


# --- Chain 8: the failed-stop-orphan window (issues #2467 / #2471 / #2476) --

# The message the Worker attaches to every refusal over a recorded failed-stop
# orphan (instancemanager's ``orphanPendingMsg``). Carried verbatim so the chain
# reads like the wire traffic it models; the API discriminates on the CODE.
_ORPHAN_MSG = "instancemanager: server has a failed-stop orphan pending termination"


def _orphan_holding_worker(
    worker: uuid.UUID, server_id: ServerId, *, holds_working_set: bool = False
) -> FakeControlPlane:
    """A Worker that has recorded a failed-stop orphan for the server.

    Every verb the API can aim at it during the window is answered the way the
    real instancemanager answers it: the start replay's two legs and a snapshot
    are refused over the orphan with the code the SHARED CONTRACT TABLE says the
    Worker emits for the ``orphan_pending`` precondition, while a stop or restart
    fails with the unclassified ``INTERNAL`` its driver Stop produces when it
    cannot confirm termination.

    Reading those codes from the table rather than hardcoding them is what makes
    this chain a test of the API's *handling* of the refusal: flip the row and the
    invariant below — the row is never converged to observed=running — must still
    hold. It did not before issue #2476.

    ``holds_working_set`` reports a held generation so ``redispatch_start`` skips
    the hydrate and the refusal lands on the START leg instead of the hydrate one;
    both legs reach the API's convergence sites, so the chain drives each once.
    """

    return FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), server_id): 0} if holds_working_set else {},
        outcomes={
            "hydrate": CommandOutcome(
                status=worker_status("HydrateTrigger", "orphan_pending"),
                message=_ORPHAN_MSG,
            ),
            "start": CommandOutcome(
                status=worker_status("StartServer", "orphan_pending"),
                message=_ORPHAN_MSG,
            ),
            "snapshot": CommandOutcome(
                status=worker_status("SnapshotTrigger", "orphan_pending"),
                message=_ORPHAN_MSG,
            ),
            "stop": CommandOutcome(
                status=CommandStatus.INTERNAL,
                message="instancemanager: stop: could not confirm termination",
            ),
            "restart": CommandOutcome(
                status=CommandStatus.INTERNAL,
                message="instancemanager: restart stop: could not confirm termination",
            ),
        },
    )


async def _reconcilable_ids(engine: AsyncEngine) -> list[ServerId]:
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        return [candidate.id for candidate in await uow.servers.list_reconcilable()]


async def test_failed_restart_stop_orphan_window_never_converges_running(
    engine: AsyncEngine,
) -> None:
    """start -> restart whose STOP leg cannot confirm termination (the Worker
    records a failed-stop orphan) -> every start replay is refused over that orphan
    -> assert observed NEVER becomes running while the window lasts -> the Worker's
    converger terminates the LIVE orphan and reports stopped -> the reconciler
    relaunches against the same Worker.

    Issue #2467's wedge, discharged per #2471. ``reserve()`` answers one code for
    "already running" and "orphan pending", and both API convergence sites
    (``StartServer.__call__`` and ``redispatch_start``) read that code as positive
    evidence the instance is live — so a refusal that means "I am still trying to
    kill this" manufactured ``observed=running``. A converged row is settled, so
    the reconciler stops selecting it: the divergence the converger is working
    disappears from the API's view, and for an orphan whose process is already dead
    nothing ever repairs it.

    Under issue #2476 the orphan refusal is BUSY instead, which both sites already
    handle correctly — keep the assignment and the intent, write no row, retry
    later. The row therefore sits honestly diverged for the whole window, which is
    what this chain asserts tick by tick.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )

    # The operator restarts. The Worker's stop leg cannot confirm the process
    # terminated, so it records a failed-stop orphan and answers with the
    # unclassified INTERNAL its driver Stop produced. RestartServer commits no
    # state change, so desired stays running.
    with pytest.raises(CommandDispatchError):
        await _restart_server_use_case(
            engine, _orphan_holding_worker(worker, server_id), clock
        )(community_id=community, server_id=server_id)

    # The Worker emitted stopping on entry to that Stop (issue #2452), and then —
    # holding the orphan and unable to say whether its process is alive — reports
    # the id as unknown (issues #2474/#2475).
    for state in ("stopping", "unknown"):
        await _sink(engine, clock).record_observed_state(
            server_id=str(server_id.value),
            worker_id=str(worker),
            state=state,
            observed_at=clock.now(),
        )

    # The window. Each tick replays the start to the SAME Worker, which refuses it
    # over the orphan — once on the hydrate leg, once on the start leg (a held
    # working set skips the hydrate). Neither may converge the row.
    for holds in (False, True):
        refusing = _orphan_holding_worker(worker, server_id, holds_working_set=holds)
        await _reconciler_tick(engine, refusing, clock)
        assert [kind for kind, _, _ in refusing.dispatched] == (
            ["start"] if holds else ["hydrate"]
        )
        during = await _load(engine, server_id)
        assert during is not None
        assert during.observed_state is not ObservedState.RUNNING
        # The intent and the assignment stand: this Worker owns the id until the
        # orphan resolves, and no other may be given the server (stickiness).
        assert during.desired_state is DesiredState.RUNNING
        assert during.assigned_worker_id == WorkerId(worker)
        # And the divergence SURVIVES the refusal, so the next tick selects it
        # again. A converged observed=running would have removed it from this list
        # permanently — the shape of #2467's wedge.
        assert await _reconcilable_ids(engine) == [server_id]

    # The orphan was LIVE: the converger's retry stop reaches the process, the
    # record is retired, and the Worker reports the terminal state.
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopped",
        observed_at=clock.now(),
    )

    # With the orphan gone the very next tick relaunches for real, honouring the
    # running intent the operator never withdrew.
    healthy = FakeControlPlane(place_to=WorkerId(worker))
    await _reconciler_tick(engine, healthy, clock)
    assert [kind for kind, _, _ in healthy.dispatched] == ["hydrate", "start"]
    relaunched = await _load(engine, server_id)
    assert relaunched is not None
    assert relaunched.desired_state is DesiredState.RUNNING
    assert relaunched.assigned_worker_id == WorkerId(worker)


async def test_dead_failed_stop_orphan_window_ends_in_snapshot_and_release(
    engine: AsyncEngine,
) -> None:
    """The same window over a DEAD orphan — the process was already gone and the
    Worker merely could not confirm it — with the operator withdrawing the running
    intent partway through: start -> restart whose stop leg fails -> refused start
    replays that never converge running -> operator stops (the stop fails the same
    way, desired=stopped stands) -> the converger confirms the process dead, retires
    the record and reports stopped -> the reconciler takes the final snapshot and
    releases the assignment -> the server is startable again.

    The dead orphan is #2467's own criterion and the harder half: for a live orphan
    the manufactured ``observed=running`` was at least accidentally true, so the
    row healed when the process later died. For a dead one it is simply false and
    permanent — no process remains to emit a StatusChange, and a converged row is
    never re-selected. The API cannot tell the two apart from the refusal (the
    Worker cannot either, which is why it now answers BUSY for both), so the
    invariant has to hold without knowing which it is.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id

    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )

    with pytest.raises(CommandDispatchError):
        await _restart_server_use_case(
            engine, _orphan_holding_worker(worker, server_id), clock
        )(community_id=community, server_id=server_id)
    for state in ("stopping", "unknown"):
        await _sink(engine, clock).record_observed_state(
            server_id=str(server_id.value),
            worker_id=str(worker),
            state=state,
            observed_at=clock.now(),
        )

    refusing = _orphan_holding_worker(worker, server_id)
    await _reconciler_tick(engine, refusing, clock)
    during = await _load(engine, server_id)
    assert during is not None
    assert during.observed_state is not ObservedState.RUNNING
    assert await _reconcilable_ids(engine) == [server_id]

    # The operator gives up on the restart and stops the server. The stop reaches
    # the Worker, whose retry of the driver Stop still cannot confirm termination,
    # so the dispatch fails — StopServer deliberately does not compensate (issue
    # #2435), leaving desired=stopped over the unresolved orphan.
    with pytest.raises(CommandDispatchError):
        await _stop_server_use_case(
            engine, _orphan_holding_worker(worker, server_id), clock
        )(community_id=community, server_id=server_id)
    after_stop = await _load(engine, server_id)
    assert after_stop is not None
    assert after_stop.desired_state is DesiredState.STOPPED
    assert after_stop.observed_state is not ObservedState.RUNNING
    assert after_stop.assigned_worker_id == WorkerId(worker)

    # The converger's probes confirm the process dead, so it retires the record and
    # reports the terminal state it could never observe from the driver Stop.
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="stopped",
        observed_at=clock.now(),
    )

    # (stopped, stopped, assigned): the reconciler takes the final snapshot the
    # failed stop never got, then releases the assignment.
    releasing = FakeControlPlane()
    await _reconciler_tick(engine, releasing, clock)
    assert [kind for kind, _, _ in releasing.dispatched] == ["snapshot"]
    released = await _load(engine, server_id)
    assert released is not None
    assert released.assigned_worker_id is None

    # The row is startable again, on any Worker.
    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == WorkerId(next_worker)


# --- A finished stop whose write fails during a database outage (issue #3441)

# The stock graces: the scenarios below act between them, so they show which one
# the reconciler took.
_STOCK_GRACE = 660
_STOCK_SHORT_STOP_GRACE = 30


class _Outage:
    """A database outage a scenario switches on and off.

    While ``down``, each session the factory opens is bound to a port nothing
    listens on, so every query fails with the driver's own connection error rather
    than an exception the test made up.
    """

    def __init__(self, engine: AsyncEngine) -> None:
        self.down = False
        self._live = create_session_factory(engine)
        self.unreachable = create_async_engine(
            "postgresql+asyncpg://mcsd:mcsd@127.0.0.1:9/mcsd_test"
        )
        self._unreachable = create_session_factory(self.unreachable)

    def factory(self) -> async_sessionmaker[AsyncSession]:
        def open_session() -> AsyncSession:
            return (self._unreachable if self.down else self._live)()

        return cast(async_sessionmaker[AsyncSession], open_session)


@pytest.fixture
async def outage(engine: AsyncEngine) -> AsyncIterator[_Outage]:
    db = _Outage(engine)
    try:
        yield db
    finally:
        await db.unreachable.dispose()


async def test_confirmed_stop_whose_write_failed_converges_on_the_short_grace(
    engine: AsyncEngine, outage: _Outage
) -> None:
    """start -> stop that the Worker confirms while the database goes down -> the
    post-stop write fails -> the database recovers -> the reconciler converges the
    row on the short grace -> start succeeds.

    Without the record of the finished stop the row reads as a stop that may never
    have been sent, so it waited the full grace, and every start until then answered
    409 because the row was still assigned (issue #3441).
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id
    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )

    class _DatabaseFailsDuringStop(FakeControlPlane):
        async def stop(
            self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
        ) -> CommandOutcome:
            outcome = await super().stop(
                worker_id=worker_id, server_id=server_id, force=force
            )
            outage.down = True
            return outcome

    unrecorded = UnrecordedStops()
    with pytest.raises(OSError):
        await _stop_server_use_case(
            engine,
            _DatabaseFailsDuringStop(place_to=WorkerId(worker)),
            clock,
            unrecorded_stops=unrecorded,
            session_factory=outage.factory(),
        )(community_id=community, server_id=server_id)
    outage.down = False

    # The stop intent landed before the outage; nothing after it did.
    stuck = await _load(engine, server_id)
    assert stuck is not None
    assert stuck.desired_state is DesiredState.STOPPED
    assert stuck.observed_state is ObservedState.RUNNING
    assert stuck.assigned_worker_id == WorkerId(worker)
    recorded = unrecorded.recorded_at(server_id)
    assert recorded is not None

    replay = FakeControlPlane()
    clock.set(recorded + dt.timedelta(seconds=_STOCK_SHORT_STOP_GRACE + 1))
    await _reconciler_tick(
        engine,
        replay,
        clock,
        grace_seconds=_STOCK_GRACE,
        refused_stop_grace_seconds=_STOCK_SHORT_STOP_GRACE,
        unrecorded_stops=unrecorded,
    )
    assert [kind for kind, _, _ in replay.dispatched] == ["stop", "snapshot"]
    released = await _load(engine, server_id)
    assert released is not None
    assert released.observed_state is ObservedState.STOPPED
    assert released.assigned_worker_id is None

    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.assigned_worker_id == WorkerId(next_worker)


async def test_late_snapshot_release_whose_write_failed_converges_on_the_short_grace(
    engine: AsyncEngine, outage: _Outage
) -> None:
    """start -> stop whose final snapshot times out (assignment held) -> the late
    result arrives while the database is down, so its release fails -> the database
    recovers -> the reconciler releases on the short grace.

    The control plane drops the snapshot's record before the release is written, so
    no later result can retry it (issue #3441).
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id
    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)

    class _SnapshotTimesOut(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            raise WorkerUnavailableError(str(worker_id.value), upload_may_be_live=True)

    await _stop_server_use_case(
        engine, _SnapshotTimesOut(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    held = await _load(engine, server_id)
    assert held is not None
    assert held.observed_state is ObservedState.STOPPED
    assert held.assigned_worker_id == WorkerId(worker)

    # The abandoned snapshot's late result reaches the real control-plane state and
    # sink while the database is down.
    unrecorded = UnrecordedStops()
    state = ControlPlaneState(
        late_snapshot_sink=ServersLateSnapshotResultSink(
            outage.factory(),
            store_generation=FakeStoreGenerationReader(),
            control_plane=FakeControlPlane(),
            clock=clock,
            stop_convergence=StopConvergenceGuard(),
            unrecorded_stops=unrecorded,
            unannounced_refusals=UnannouncedRefusals(),
        )
    )
    reporter = FleetWorkerId(str(worker))
    state.register_pending(
        "final-snapshot", reporter, snapshot_server_id=str(server_id.value)
    )
    state.discard_pending("final-snapshot")
    outage.down = True
    # Read after the stop that held the row, as a late result always is: the
    # release's record carries this instant (issue #4117).
    with pytest.raises(OSError):
        await state.resolve(
            "final-snapshot",
            reporter,
            pb.CommandResult(success=True),
            received_at=clock.now(),
        )
    outage.down = False
    assert not state.final_snapshot_outstanding(str(server_id.value))
    still_held = await _load(engine, server_id)
    assert still_held is not None
    assert still_held.assigned_worker_id == WorkerId(worker)
    recorded = unrecorded.recorded_at(server_id)
    assert recorded is not None

    releasing = FakeControlPlane()
    clock.set(recorded + dt.timedelta(seconds=_STOCK_SHORT_STOP_GRACE + 1))
    await _reconciler_tick(
        engine,
        releasing,
        clock,
        grace_seconds=_STOCK_GRACE,
        refused_stop_grace_seconds=_STOCK_SHORT_STOP_GRACE,
        unrecorded_stops=unrecorded,
    )
    assert [kind for kind, _, _ in releasing.dispatched] == ["snapshot"]
    released = await _load(engine, server_id)
    assert released is not None
    assert released.assigned_worker_id is None


async def test_recovery_whose_release_failed_retries_on_the_short_grace(
    engine: AsyncEngine, outage: _Outage
) -> None:
    """start -> stop whose release fails as the database goes down -> the database
    recovers -> a short-grace recovery re-drives the final snapshot, and its own
    release fails as the database goes down again -> the database recovers -> the
    next recovery runs on the short grace -> start succeeds.

    The recovery's snapshot dispatch forgets the record, so without recording its
    own failed release the next recovery waited the full grace (issue #3619).
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id = server.id
    community = server.community_id
    worker = uuid.uuid4()
    await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(worker)), clock
    )(community_id=community, server_id=server_id)
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker),
        state="running",
        observed_at=clock.now(),
    )

    class _DatabaseFailsDuringSnapshot(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            outcome = await super().snapshot(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                final=final,
                hold=hold,
            )
            outage.down = True
            return outcome

    unrecorded = UnrecordedStops()
    with pytest.raises(OSError):
        await _stop_server_use_case(
            engine,
            _DatabaseFailsDuringSnapshot(place_to=WorkerId(worker)),
            clock,
            unrecorded_stops=unrecorded,
            session_factory=outage.factory(),
        )(community_id=community, server_id=server_id)
    outage.down = False
    stuck = await _load(engine, server_id)
    assert stuck is not None
    assert stuck.observed_state is ObservedState.STOPPED
    assert stuck.assigned_worker_id == WorkerId(worker)
    first = unrecorded.recorded_at(server_id)
    assert first is not None

    # The recovery takes the short grace, and its release fails the same way.
    recovery = _DatabaseFailsDuringSnapshot()
    clock.set(first + dt.timedelta(seconds=_STOCK_SHORT_STOP_GRACE + 1))
    await _reconciler_tick(
        engine,
        recovery,
        clock,
        grace_seconds=_STOCK_GRACE,
        refused_stop_grace_seconds=_STOCK_SHORT_STOP_GRACE,
        unrecorded_stops=unrecorded,
        stop_session_factory=outage.factory(),
    )
    outage.down = False
    assert [kind for kind, _, _ in recovery.dispatched] == ["snapshot"]
    still_held = await _load(engine, server_id)
    assert still_held is not None
    assert still_held.assigned_worker_id == WorkerId(worker)

    # Past the backoff (base 30 s) and well within the full grace.
    retry = FakeControlPlane()
    retry_at = first + dt.timedelta(seconds=_STOCK_SHORT_STOP_GRACE + 1 + 60)
    assert stuck.observed_at is not None
    assert retry_at - stuck.observed_at < dt.timedelta(seconds=_STOCK_GRACE)
    clock.set(retry_at)
    await _reconciler_tick(
        engine,
        retry,
        clock,
        grace_seconds=_STOCK_GRACE,
        refused_stop_grace_seconds=_STOCK_SHORT_STOP_GRACE,
        unrecorded_stops=unrecorded,
    )
    assert [kind for kind, _, _ in retry.dispatched] == ["snapshot"]
    released = await _load(engine, server_id)
    assert released is not None
    assert released.assigned_worker_id is None

    next_worker = uuid.uuid4()
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=WorkerId(next_worker)), clock
    )(community_id=community, server_id=server_id)
    assert restarted.assigned_worker_id == WorkerId(next_worker)


# --- A stop during a re-sent start's wait (issue #4024) ----------------------


class _StopAnswersOnRelease(FakeControlPlane):
    """A Worker whose stop answers OK once ``release`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.stop_sent = asyncio.Event()
        self.release = asyncio.Event()

    async def stop(
        self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
    ) -> CommandOutcome:
        await super().stop(worker_id=worker_id, server_id=server_id, force=force)
        self.stop_sent.set()
        await self.release.wait()
        return CommandOutcome(status=CommandStatus.OK)


class _WaitRunsAStop(FakeStoreGenerationReader):
    """A store whose wait for the Worker's uploads runs a stop until it is sent."""

    def __init__(self, stop: StopServer, cp: _StopAnswersOnRelease) -> None:
        super().__init__()
        self._stop = stop
        self._cp = cp
        self.stops: list[asyncio.Task[Server]] = []

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        self.stops.append(
            asyncio.create_task(
                self._stop(community_id=community_id, server_id=server_id)
            )
        )
        await self._cp.stop_sent.wait()
        return True


async def test_a_stop_during_a_re_sent_starts_wait_takes_its_final_snapshot(
    engine: AsyncEngine,
) -> None:
    """A re-sent start marks the row, and a stop commits during its wait.

    The start sends no hydrate, and finds the row the stop holds by the
    ``updated_at`` its flip wrote, which the stop's bump recorded. That stamp
    comes from the wall clock, so this compares it with the value PostgreSQL
    returns from ``timestamptz``. The start puts the mark back, and the stop,
    answered after that, takes its final snapshot.
    """

    clock = SystemClock()
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    await _start_server_use_case(engine, FakeControlPlane(place_to=worker), clock)(
        community_id=server.community_id, server_id=server.id
    )
    intents = StopIntentCounter()
    cp = _StopAnswersOnRelease()
    stop = replace(_stop_server_use_case(engine, cp, clock), stop_intents=intents)
    reader = _WaitRunsAStop(stop, cp)
    start = replace(
        _start_server_use_case(engine, cp, clock, reader), stop_intents=intents
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await start.redispatch_start(
            community_id=server.community_id, server_id=server.id
        )
    marked = await _load(engine, server.id)
    cp.release.set()
    await reader.stops[0]

    assert marked is not None
    assert (marked.desired_state, marked.awaiting_hydrate) == (
        DesiredState.STOPPED,
        False,
    )
    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]
    released = await _load(engine, server.id)
    assert released is not None
    assert released.assigned_worker_id is None


# --- The release of a held server without its final snapshot (issue #4055) --


async def test_a_refused_final_snapshot_hold_is_released_without_it_then_starts(
    engine: AsyncEngine,
) -> None:
    """start -> stop whose final snapshot the Worker refuses: the row is held with
    the refusal recorded -> a forced stop still sends the final snapshot -> the
    release without it frees the row and publishes the release -> a start places
    the server on another Worker.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id, community = server.id, server.community_id
    worker = WorkerId(uuid.uuid4())
    await _start_server_use_case(engine, FakeControlPlane(place_to=worker), clock)(
        community_id=community, server_id=server_id
    )
    refusing = FakeControlPlane(
        place_to=worker,
        outcomes={"snapshot": CommandOutcome(status=CommandStatus.UNAVAILABLE)},
    )
    await _stop_server_use_case(engine, refusing, clock)(
        community_id=community, server_id=server_id
    )
    factory = create_session_factory(engine)

    # Force means "kill now" only: on a held row it still sends the final
    # snapshot, and does not release without it.
    forced = FakeControlPlane(
        place_to=worker,
        outcomes={"snapshot": CommandOutcome(status=CommandStatus.UNAVAILABLE)},
    )
    with pytest.raises(FinalSnapshotRefusedError):
        await _stop_server_use_case(engine, forced, clock)(
            community_id=community, server_id=server_id, force=True
        )
    assert [kind for kind, _, _ in forced.dispatched] == ["snapshot"]
    held = await _load(engine, server_id)
    assert held is not None
    assert held.assigned_worker_id == worker
    assert held.final_snapshot_refusal is FinalSnapshotRefusal.UNAVAILABLE

    bus = InProcessRealTimeEvents()
    watching = bus.subscribe(
        server_id=str(server_id.value), streams=frozenset({EventStream.STATUS})
    )
    released = await ReleaseHeldServer(
        uow=ServersUnitOfWork(factory, bus),
        stop_convergence=StopConvergenceGuard(),
        unannounced_refusals=UnannouncedRefusals(),
        store_generation=FakeStoreGenerationReader(),
    )(community_id=community, server_id=server_id)

    # The returned server is the row as the release wrote it (issue #4056).
    for row in (released, await _load(engine, server_id)):
        assert row is not None
        assert row.assigned_worker_id is None
        assert row.final_snapshot_refusal is None
        assert row.awaiting_hydrate is False
        assert row.desired_state is DesiredState.STOPPED
        assert row.observed_state is ObservedState.STOPPED
        assert row.observed_at == held.observed_at
    frames = []
    with contextlib.suppress(TimeoutError):
        while True:
            frames.append(await asyncio.wait_for(anext(watching), timeout=0.05))
    await watching.aclose()
    assert [frame.payload for frame in frames] == [
        {"assigned_worker_id": None, "final_snapshot_refusal": None}
    ]

    next_worker = WorkerId(uuid.uuid4())
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=next_worker), clock
    )(community_id=community, server_id=server_id)
    assert restarted.desired_state is DesiredState.RUNNING
    assert restarted.assigned_worker_id == next_worker


async def test_the_3701_sequence_ends_in_a_published_snapshot_and_a_release(
    engine: AsyncEngine,
) -> None:
    """start -> the server crashes -> the reconciler's re-sent start is refused
    UNAVAILABLE (a container it left could not be removed) -> the operator's stop
    is answered SERVER_NOT_FOUND -> its final snapshot is refused UNAVAILABLE ->
    the row stays held, and a start is refused -> the reconciler retries on the
    short grace -> the API restarts -> the next retry, past the full grace,
    publishes and releases -> a start places the server on another Worker.

    The #3701 chain. A release on the refusal lost the progression the snapshot
    owed; holding without a way for the snapshot to end the leftover deadlocked
    (#4053 gave the final snapshot that way). Here it publishes and releases.
    """

    clock = _AdvancingClock(_NOW)
    store = _StoreGeneration(1)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id, community = server.id, server.community_id
    worker = WorkerId(uuid.uuid4())
    await _start_server_use_case(engine, FakeControlPlane(place_to=worker), clock)(
        community_id=community, server_id=server_id
    )
    await _sink(engine, clock).record_observed_state(
        server_id=str(server_id.value),
        worker_id=str(worker.value),
        state="crashed",
        observed_at=clock.now(),
    )
    refused_start = FakeControlPlane(
        outcomes={"start": CommandOutcome(status=CommandStatus.UNAVAILABLE)}
    )
    await _reconciler_tick(engine, refused_start, clock)
    assert [kind for kind, _, _ in refused_start.dispatched] == ["hydrate", "start"]

    unrecorded = UnrecordedStops()
    stop = FakeControlPlane(
        outcomes={
            "stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
            "snapshot": CommandOutcome(status=CommandStatus.UNAVAILABLE),
        }
    )
    stopped = await _stop_server_use_case(
        engine, stop, clock, unrecorded_stops=unrecorded
    )(community_id=community, server_id=server_id)
    assert stopped.final_snapshot_refusal is FinalSnapshotRefusal.UNAVAILABLE
    held = await _load(engine, server_id)
    assert held is not None
    assert held.desired_state is DesiredState.STOPPED
    assert held.observed_state is ObservedState.CRASHED
    assert held.assigned_worker_id == worker
    assert held.final_snapshot_refusal is FinalSnapshotRefusal.UNAVAILABLE
    # A refused start writes nothing. That is pinned with a write owed by
    # test_start_does_not_write_while_the_final_snapshot_holds_the_server
    # (tests/servers/test_start_group_sync.py), and the store generation staying
    # put under a refusal hold on real storage by
    # test_a_server_held_by_a_refused_final_snapshot_keeps_its_world_for_the_retry
    # (tests/dataplane/test_final_snapshot_held_assignment.py).
    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server_use_case(
            engine, FakeControlPlane(place_to=WorkerId(uuid.uuid4())), clock
        )(community_id=community, server_id=server_id)

    # The refusal selects the short grace, which runs from the row's last report
    # or intent commit: the marker's write moved no stamp, so the record stands.
    refused_at = unrecorded.recorded_at(server_id)
    assert refused_at is not None
    since = max(held.updated_at, held.observed_at or held.updated_at)
    still_refused = FakeControlPlane(
        outcomes={"snapshot": CommandOutcome(status=CommandStatus.UNAVAILABLE)}
    )
    clock.set(refused_at + dt.timedelta(seconds=_STOCK_SHORT_STOP_GRACE + 1))
    await _reconciler_tick(
        engine,
        still_refused,
        clock,
        grace_seconds=_STOCK_GRACE,
        refused_stop_grace_seconds=_STOCK_SHORT_STOP_GRACE,
        unrecorded_stops=unrecorded,
    )
    assert [kind for kind, _, _ in still_refused.dispatched] == ["snapshot"]
    assert (await _load(engine, server_id)) == held

    # An API restart loses the record, not the hold: the row is held as it was,
    # and the new process waits the full grace before it retries.
    retry = _PublishingControlPlane(store, place_to=worker, held={})
    clock.set(since + dt.timedelta(seconds=_STOCK_GRACE - 1))
    await _reconciler_tick(
        engine,
        retry,
        clock,
        grace_seconds=_STOCK_GRACE,
        refused_stop_grace_seconds=_STOCK_SHORT_STOP_GRACE,
    )
    assert retry.dispatched == []
    clock.set(since + dt.timedelta(seconds=_STOCK_GRACE + 1))
    await _reconciler_tick(
        engine,
        retry,
        clock,
        grace_seconds=_STOCK_GRACE,
        refused_stop_grace_seconds=_STOCK_SHORT_STOP_GRACE,
    )
    assert [kind for kind, _, _ in retry.dispatched] == ["snapshot"]
    assert store.generation == 2
    released = await _load(engine, server_id)
    assert released is not None
    assert released.assigned_worker_id is None
    assert released.final_snapshot_refusal is None
    assert released.observed_state is ObservedState.CRASHED

    next_worker = WorkerId(uuid.uuid4())
    restarted = await _start_server_use_case(
        engine, FakeControlPlane(place_to=next_worker), clock, store
    )(community_id=community, server_id=server_id)
    assert restarted.assigned_worker_id == next_worker


# --- A stop of a held server while its Worker is gone (issue #4111) ----------


class _SnapshotMeetingADrop(FakeControlPlane):
    """A fake whose snapshot is in flight when its Worker's session ends."""

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self.dispatched.append(("snapshot", worker_id, server_id))
        self.end_session(worker_id, at=_NOW)
        raise WorkerUnavailableError(
            str(worker_id.value),
            session_ended_in_flight=True,
            worker_state=UnavailableWorkerState.NOT_CONNECTED,
        )


async def test_a_held_server_stays_held_through_a_drop_until_its_worker_returns(
    engine: AsyncEngine,
) -> None:
    """start -> stop whose final snapshot the Worker refuses: held -> the
    operator's re-stop retries the snapshot, and the Worker drops while it is in
    flight: still held, with the refusal -> the drop marks the server unknown ->
    a stop while the Worker is gone answers worker_unavailable and changes
    nothing -> the Worker returns, and a stop takes the snapshot, which
    publishes, and releases the server.
    """

    clock = _AdvancingClock(_NOW)
    store = _StoreGeneration(1)
    server = await _create_server(engine, FakeFileStore(), clock)
    server_id, community = server.id, server.community_id
    worker = WorkerId(uuid.uuid4())
    await _start_server_use_case(engine, FakeControlPlane(place_to=worker), clock)(
        community_id=community, server_id=server_id
    )
    refusing = FakeControlPlane(
        outcomes={"snapshot": CommandOutcome(status=CommandStatus.UNAVAILABLE)}
    )
    await _stop_server_use_case(engine, refusing, clock)(
        community_id=community, server_id=server_id
    )

    dropping = _SnapshotMeetingADrop()
    with pytest.raises(WorkerUnavailableError):
        await _stop_server_use_case(engine, dropping, clock)(
            community_id=community, server_id=server_id
        )
    assert [kind for kind, _, _ in dropping.dispatched] == ["snapshot"]
    await _sink(engine, clock).mark_worker_servers_unknown(worker_id=str(worker.value))
    held = await _load(engine, server_id)
    assert held is not None
    assert held.observed_state is ObservedState.UNKNOWN
    assert held.assigned_worker_id == worker
    assert held.final_snapshot_refusal is FinalSnapshotRefusal.UNAVAILABLE

    gone = FakeControlPlane(connected={worker: False})
    with pytest.raises(WorkerUnavailableError) as excinfo:
        await _stop_server_use_case(engine, gone, clock)(
            community_id=community, server_id=server_id
        )
    assert excinfo.value.worker_state is UnavailableWorkerState.NOT_CONNECTED
    assert gone.dispatched == []
    assert (await _load(engine, server_id)) == held

    back = _PublishingControlPlane(store, place_to=worker, held={})
    released = await _stop_server_use_case(engine, back, clock)(
        community_id=community, server_id=server_id
    )
    assert [kind for kind, _, _ in back.dispatched] == ["stop", "snapshot"]
    assert store.generation == 2
    for row in (released, await _load(engine, server_id)):
        assert row is not None
        assert row.assigned_worker_id is None
        assert row.final_snapshot_refusal is None


# --- A Worker's report adopts the instance a kept start found (issue #4728) --


async def test_a_running_report_that_adopts_a_kept_servers_instance_audits_it(
    engine: AsyncEngine,
) -> None:
    """start whose hydrate the Worker refuses BUSY: the server is kept on that
    Worker and awaits its hydrate -> the Worker reports the instance it runs as
    running: the report adopts that instance, so it clears the mark and records
    one ``server:adopt_instance`` row, with no actor.
    """

    clock = _AdvancingClock(_NOW)
    server = await _create_server(engine, FakeFileStore(), clock)
    worker = WorkerId(uuid.uuid4())
    refusing = FakeControlPlane(
        place_to=worker,
        outcomes={
            "hydrate": CommandOutcome(
                status=worker_status("HydrateTrigger", "command_in_flight"),
                message="instancemanager: a lifecycle command is already in flight",
            )
        },
    )
    with pytest.raises(CommandDispatchError):
        await _start_server_use_case(engine, refusing, clock)(
            community_id=server.community_id, server_id=server.id
        )
    kept = await _load(engine, server.id)
    assert kept is not None
    assert (kept.assigned_worker_id, kept.awaiting_hydrate) == (worker, True)
    recorder = RecordingAuditRecorder()
    sink = ServersServerStateSink(
        create_session_factory(engine),
        clock=clock,
        real_time_events=InProcessRealTimeEvents(),
        audit=recorder,
    )

    applied = await sink.record_observed_state(
        server_id=str(server.id.value),
        worker_id=str(worker.value),
        state="running",
        observed_at=clock.now(),
    )

    assert applied is True
    adopted = await _load(engine, server.id)
    assert adopted is not None
    assert (adopted.observed_state, adopted.awaiting_hydrate) == (
        ObservedState.RUNNING,
        False,
    )
    assert recorder.events == [
        AuditEvent(
            operation=ops.SERVER_ADOPT_INSTANCE,
            outcome=Outcome.SUCCESS,
            actor_id=None,
            community_id=server.community_id.value,
            target_type=ops.TARGET_SERVER,
            target_id=server.id.value,
        )
    ]
