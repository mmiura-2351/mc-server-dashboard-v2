"""Use-case tests for SetWorkerDrain's stop-on-drain orchestration (FR-WRK-5).

Drain flips the registry flag AND marks every assigned, desired-running server
``desired=stopped`` (the reconciler's redispatch_stop then drives the actual
graceful stop + final snapshot). The stop half is reached through the fleet-owned
``AssignedServerStopper`` Port (#2578), so these compose the real adapter over the
servers use case and in-memory fakes (no DB, no gRPC) and drive: the per-server
CAS, idempotent re-drain, the returned count, that un-drain does NOT resurrect
desired=running, and that the registry flag flips only once the stops commit.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid

import pytest

from mc_server_dashboard_api.fleet.adapters.assigned_server_stopper import (
    ServersAssignedServerStopper,
)
from mc_server_dashboard_api.fleet.adapters.control_plane import (
    ControlPlaneState,
    GrpcControlPlane,
)
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.application.set_worker_drain import (
    SetWorkerDrain,
    WorkerDrainLocks,
)
from mc_server_dashboard_api.fleet.domain.assigned_server_stopper import (
    AssignedServerStopper,
)
from mc_server_dashboard_api.fleet.domain.entities import WorkerStatus
from mc_server_dashboard_api.fleet.domain.registry import SessionToken
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId
from mc_server_dashboard_api.servers.adapters.control_plane import (
    FleetControlPlaneAdapter,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    StartServer,
    StopServer,
    StopServersAssignedToWorker,
)
from mc_server_dashboard_api.servers.application.reconciler import RunReconcilerTick
from mc_server_dashboard_api.servers.application.stop_dispatch_refusals import (
    StopDispatchRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    WorkerId as ServersWorkerId,
)
from tests.fleet.fakes import FakeClock, FakeWorkerDrainStore, make_worker
from tests.servers.fakes import FakeClock as ServersFakeClock
from tests.servers.fakes import (
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)

_T0 = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_WORKER_UUID = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER_UUID = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _server(
    *,
    desired: DesiredState,
    observed: ObservedState,
    worker_uuid: uuid.UUID | None,
) -> Server:
    return Server(
        id=ServerId(uuid.uuid4()),
        community_id=CommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=(
            None if worker_uuid is None else ServersWorkerId(worker_uuid)
        ),
        created_at=_T0,
        updated_at=_T0,
    )


def _registry() -> InMemoryWorkerRegistry:
    return _registered()[0]


def _registered() -> tuple[InMemoryWorkerRegistry, SessionToken]:
    registry = InMemoryWorkerRegistry(
        clock=FakeClock(_T0), heartbeat_timeout=dt.timedelta(seconds=30)
    )
    session = registry.register(make_worker(worker_id=str(_WORKER_UUID), at=_T0))
    return registry, session


def _stopper(
    uow: FakeUnitOfWork, registry: InMemoryWorkerRegistry
) -> ServersAssignedServerStopper:
    # The servers seam over the same registry, as wired in production: the stop
    # pass drops each flip's placement load there (issue #3849).
    control_plane = FleetControlPlaneAdapter(
        registry=registry,
        control_plane=GrpcControlPlane(
            ControlPlaneState(), clock=FakeClock(_T0), timeout_seconds=30
        ),
    )
    return ServersAssignedServerStopper(
        stop_servers=StopServersAssignedToWorker(
            uow=uow, clock=ServersFakeClock(_T0), control_plane=control_plane
        )
    )


def _use_case(
    registry: InMemoryWorkerRegistry,
    uow: FakeUnitOfWork,
    drain_store: FakeWorkerDrainStore | None = None,
) -> SetWorkerDrain:
    return SetWorkerDrain(
        registry=registry,
        stopper=_stopper(uow, registry),
        drain_store=FakeWorkerDrainStore() if drain_store is None else drain_store,
        locks=WorkerDrainLocks(),
    )


def _status(registry: InMemoryWorkerRegistry, worker_id: WorkerId) -> WorkerStatus:
    snapshot = registry.get(worker_id)
    assert snapshot is not None
    return snapshot.status


def _assigned_count(registry: InMemoryWorkerRegistry, worker_id: WorkerId) -> int:
    snapshot = registry.get(worker_id)
    assert snapshot is not None
    return snapshot.assigned_count


class _FailingCommitUnitOfWork(FakeUnitOfWork):
    """A FakeUnitOfWork whose commit raises, to exercise the rollback path.

    It also rolls the block back on the way out, which the plain fake does not: its
    repository writes straight into a dict, while a real transaction discards
    everything the failed commit staged. Without that, "the servers are untouched"
    could not be asserted at all.
    """

    async def __aenter__(self) -> "_FailingCommitUnitOfWork":
        self._snapshot = {
            server_id: self.servers._copy(server)
            for server_id, server in self.servers.by_id.items()
        }
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.servers.by_id.clear()
        self.servers.by_id.update(self._snapshot)

    async def commit(self) -> None:
        raise RuntimeError("forced commit failure")


class _GatedDrainStore(FakeWorkerDrainStore):
    """Holds its first write open after the row change, as a slow session exit.

    The row is already changed (committed) when the write parks, so a toggle that
    overlaps it sees the new row while the parked call has not yet updated the
    registry.
    """

    def __init__(self) -> None:
        super().__init__()
        self.written = asyncio.Event()
        self.release = asyncio.Event()
        self._gated = True

    async def _hold(self) -> None:
        if self._gated:
            self._gated = False
            self.written.set()
            await self.release.wait()

    async def drain(self, worker_id: WorkerId) -> None:
        await super().drain(worker_id)
        await self._hold()

    async def undrain(self, worker_id: WorkerId) -> None:
        await super().undrain(worker_id)
        await self._hold()


class _RecordingStopper(AssignedServerStopper):
    """Records the Worker's registry status as seen from inside the stop pass."""

    def __init__(self, registry: InMemoryWorkerRegistry) -> None:
        self.registry = registry
        self.status_during_stop: WorkerStatus | None = None

    async def stop_assigned(self, worker_id: WorkerId) -> list[str]:
        self.status_during_stop = _status(self.registry, worker_id)
        return []


async def test_drain_stops_assigned_running_servers_only() -> None:
    uow = FakeUnitOfWork()
    on_worker = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    other_worker = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_OTHER_UUID,
    )
    unassigned = _server(
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
        worker_uuid=None,
    )
    for s in (on_worker, other_worker, unassigned):
        uow.servers.seed(s)

    count = await _use_case(_registry(), uow)(
        worker_id=WorkerId(str(_WORKER_UUID)), draining=True
    )

    assert count == 1
    assert uow.servers.by_id[on_worker.id].desired_state is DesiredState.STOPPED
    # A server on a different worker and an unassigned one are untouched.
    assert uow.servers.by_id[other_worker.id].desired_state is DesiredState.RUNNING
    assert uow.servers.by_id[unassigned.id].desired_state is DesiredState.STOPPED


async def test_drain_keeps_assignment_for_reconciler_to_clear() -> None:
    # Drain only flips desired=stopped; the assignment is left for the reconciler's
    # redispatch_stop to clear on the confirmed stop (the convergence path).
    uow = FakeUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)

    await _use_case(_registry(), uow)(
        worker_id=WorkerId(str(_WORKER_UUID)), draining=True
    )

    assert uow.servers.by_id[s.id].assigned_worker_id == ServersWorkerId(_WORKER_UUID)


async def test_drain_skips_already_stopped_server() -> None:
    uow = FakeUnitOfWork()
    already_stopped = _server(
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(already_stopped)

    count = await _use_case(_registry(), uow)(
        worker_id=WorkerId(str(_WORKER_UUID)), draining=True
    )

    # list_desired_running_assigned excludes desired=stopped, so nothing is flipped.
    assert count == 0


async def test_redrain_is_idempotent() -> None:
    uow = FakeUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)
    registry = _registry()
    use_case = _use_case(registry, uow)

    first = await use_case(worker_id=WorkerId(str(_WORKER_UUID)), draining=True)
    second = await use_case(worker_id=WorkerId(str(_WORKER_UUID)), draining=True)

    assert first == 1
    # The second drain finds the server already desired=stopped, so it flips none.
    assert second == 0
    assert uow.servers.by_id[s.id].desired_state is DesiredState.STOPPED


async def test_undrain_does_not_resurrect_desired_running() -> None:
    uow = FakeUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)
    registry = _registry()
    use_case = _use_case(registry, uow)

    await use_case(worker_id=WorkerId(str(_WORKER_UUID)), draining=True)
    count = await use_case(worker_id=WorkerId(str(_WORKER_UUID)), draining=False)

    # Un-drain only re-enables placement: it flips no server and leaves the
    # drain-stopped server desired=stopped.
    assert count == 0
    assert uow.servers.by_id[s.id].desired_state is DesiredState.STOPPED


async def test_drain_unknown_worker_returns_none() -> None:
    uow = FakeUnitOfWork()

    result = await _use_case(_registry(), uow)(
        worker_id=WorkerId("ghost"), draining=True
    )

    assert result is None


async def test_drain_decrements_placement_load_per_stopped_server() -> None:
    # I1: drain owns the desired=running -> stopped flip, so it owns the placement
    # decrement that pairs with it (mirroring StopServer.__call__). Without this the
    # registry load stays inflated until the Worker reconnects and the tally is
    # rebuilt, skewing GET /workers and placement.
    uow = FakeUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)
    registry, session = _registered()
    worker_id = WorkerId(str(_WORKER_UUID))
    # Seed the worker's committed load to 1 (one assigned, desired-running server),
    # the truth the drain is about to flip.
    registry.set_assignment(
        worker_id, session, {str(s.id.value): 0}, registry.assignment_epoch(worker_id)
    )
    assert _assigned_count(registry, worker_id) == 1

    count = await _use_case(registry, uow)(worker_id=worker_id, draining=True)

    assert count == 1
    # The decrement (run after the commit lands) dropped the load to 0 within the
    # PUT, without waiting on a reconnect rebuild.
    assert _assigned_count(registry, worker_id) == 0


async def test_drain_does_not_decrement_when_commit_fails() -> None:
    # I1 (round 2): the decrement runs AFTER commit, so a failed commit (which
    # rolls back the CAS flips) must NOT leak decrements. Otherwise the registry
    # load would understate the still-running assignment until a reconnect rebuild.
    uow = _FailingCommitUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)
    registry, session = _registered()
    worker_id = WorkerId(str(_WORKER_UUID))
    registry.set_assignment(
        worker_id, session, {str(s.id.value): 0}, registry.assignment_epoch(worker_id)
    )
    assert _assigned_count(registry, worker_id) == 1

    with pytest.raises(RuntimeError, match="forced commit failure"):
        await _use_case(registry, uow)(worker_id=worker_id, draining=True)

    # The CAS flips rolled back with the commit; the load stays at its pre-drain
    # value rather than leaking a decrement.
    assert _assigned_count(registry, worker_id) == 1


async def test_drain_does_not_mark_draining_when_the_stop_fails() -> None:
    # Ordering (#2578): the registry flag flips only AFTER the servers side has
    # committed, so a failed commit leaves BOTH sides where they were — rather than
    # a Worker advertised as draining whose servers are still desired=running, which
    # nothing would ever converge.
    uow = _FailingCommitUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)
    registry = _registry()
    worker_id = WorkerId(str(_WORKER_UUID))

    with pytest.raises(RuntimeError, match="forced commit failure"):
        await _use_case(registry, uow)(worker_id=worker_id, draining=True)

    assert _status(registry, worker_id) is WorkerStatus.ONLINE
    assert uow.servers.by_id[s.id].desired_state is DesiredState.RUNNING


async def test_drain_marks_draining_only_after_the_stops_commit() -> None:
    # The other half of the ordering pin: the flag is still unset while the stop
    # pass runs, and set once it returns.
    registry = _registry()
    worker_id = WorkerId(str(_WORKER_UUID))
    stopper = _RecordingStopper(registry)

    count = await SetWorkerDrain(
        registry=registry,
        stopper=stopper,
        drain_store=FakeWorkerDrainStore(),
        locks=WorkerDrainLocks(),
    )(worker_id=worker_id, draining=True)

    assert count == 0
    assert stopper.status_during_stop is WorkerStatus.ONLINE
    assert _status(registry, worker_id) is WorkerStatus.DRAINING


async def test_drain_and_undrain_persist_the_intent() -> None:
    # Drain intent is durable (issue #3535): PUT records the Worker in the drain
    # store and DELETE clears it, each idempotently.
    store = FakeWorkerDrainStore()
    use_case = _use_case(_registry(), FakeUnitOfWork(), store)
    worker_id = WorkerId(str(_WORKER_UUID))

    await use_case(worker_id=worker_id, draining=True)
    await use_case(worker_id=worker_id, draining=True)
    assert store.ids == {worker_id}

    await use_case(worker_id=worker_id, draining=False)
    await use_case(worker_id=worker_id, draining=False)
    assert store.ids == set()


async def test_drain_of_unknown_worker_persists_nothing() -> None:
    store = FakeWorkerDrainStore()

    result = await _use_case(_registry(), FakeUnitOfWork(), store)(
        worker_id=WorkerId("ghost"), draining=True
    )

    assert result is None
    assert store.ids == set()


async def test_drain_does_not_mark_draining_when_persisting_fails() -> None:
    # The drain record commits before the in-memory flag flips: a failed write
    # leaves the registry ONLINE, so the live view never shows a drain an API
    # restart would forget.
    store = FakeWorkerDrainStore()
    store.fail = True
    registry = _registry()
    worker_id = WorkerId(str(_WORKER_UUID))

    with pytest.raises(RuntimeError, match="forced drain store failure"):
        await _use_case(registry, FakeUnitOfWork(), store)(
            worker_id=worker_id, draining=True
        )

    assert _status(registry, worker_id) is WorkerStatus.ONLINE


async def test_undrain_keeps_draining_when_persisting_fails() -> None:
    store = FakeWorkerDrainStore()
    registry = _registry()
    worker_id = WorkerId(str(_WORKER_UUID))
    use_case = _use_case(registry, FakeUnitOfWork(), store)
    await use_case(worker_id=worker_id, draining=True)
    store.fail = True

    with pytest.raises(RuntimeError, match="forced drain store failure"):
        await use_case(worker_id=worker_id, draining=False)

    assert _status(registry, worker_id) is WorkerStatus.DRAINING
    assert store.ids == {worker_id}


async def test_drain_does_not_persist_when_the_stop_fails() -> None:
    # The stops commit first: a failed stop pass records no drain, so a restart
    # cannot bring back a draining Worker whose servers are still desired=running.
    store = FakeWorkerDrainStore()
    uow = _FailingCommitUnitOfWork()
    uow.servers.seed(
        _server(
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_uuid=_WORKER_UUID,
        )
    )

    with pytest.raises(RuntimeError, match="forced commit failure"):
        await _use_case(_registry(), uow, store)(
            worker_id=WorkerId(str(_WORKER_UUID)), draining=True
        )

    assert store.ids == set()


async def test_failed_drain_record_still_sheds_the_committed_stops() -> None:
    # The stops have committed before the drain record is written, so a failed
    # write must still shed their placement load: a retried PUT finds the servers
    # already desired=stopped and stops none, the reconciler never decrements a
    # drain stop, so nothing else would ever drop it before a reconnect.
    store = FakeWorkerDrainStore()
    store.fail = True
    uow = FakeUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)
    registry, session = _registered()
    worker_id = WorkerId(str(_WORKER_UUID))
    registry.set_assignment(
        worker_id,
        session,
        {str(s.id.value): 1024},
        registry.assignment_epoch(worker_id),
    )
    use_case = _use_case(registry, uow, store)

    with pytest.raises(RuntimeError, match="forced drain store failure"):
        await use_case(worker_id=worker_id, draining=True)
    assert uow.servers.by_id[s.id].desired_state is DesiredState.STOPPED

    store.fail = False
    assert await use_case(worker_id=worker_id, draining=True) == 0
    await use_case(worker_id=worker_id, draining=False)

    assert _assigned_count(registry, worker_id) == 0
    [candidate] = registry.candidates_for_placement()
    assert candidate.worker_id == worker_id
    assert candidate.load == 0
    assert candidate.committed_memory_mb == 0


@pytest.mark.parametrize(
    "first_draining", [True, False], ids=["put-first", "delete-first"]
)
async def test_overlapping_toggles_leave_record_and_registry_agreeing(
    first_draining: bool,
) -> None:
    # The first toggle's write has changed the row but not returned (its session is
    # still closing) when the opposite toggle arrives. Toggles of one Worker are
    # serialised across the write AND the registry update, so the second runs only
    # once the first has finished, and the record and the live flag both end at the
    # last toggle's intent instead of disagreeing (a restart would then flip it).
    store = _GatedDrainStore()
    registry = _registry()
    worker_id = WorkerId(str(_WORKER_UUID))
    use_case = _use_case(registry, FakeUnitOfWork(), store)

    first = asyncio.create_task(use_case(worker_id=worker_id, draining=first_draining))
    await store.written.wait()
    second = asyncio.create_task(
        use_case(worker_id=worker_id, draining=not first_draining)
    )
    # Let the second toggle run as far as it can before the first resumes.
    for _ in range(20):
        await asyncio.sleep(0)
    store.release.set()
    await asyncio.gather(first, second)

    last_draining = not first_draining
    assert (worker_id in store.ids) is last_draining
    expected = WorkerStatus.DRAINING if last_draining else WorkerStatus.ONLINE
    assert _status(registry, worker_id) is expected


async def test_drain_converges_through_reconciler_with_final_snapshot() -> None:
    # B1: prove the drain use case + the reconciler tick (driven against the SAME
    # uow) produce the final snapshot by composition (#845 holds the stop scratch,
    # #849 gave redispatch_stop the snapshot leg). Drain marks desired=stopped while
    # observed=running; the reconciler then redispatch_stops, and that stop now
    # dispatches the post-stop final snapshot to the assigned Worker.
    uow = FakeUnitOfWork()
    s = _server(
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_uuid=_WORKER_UUID,
    )
    uow.servers.seed(s)

    await _use_case(_registry(), uow)(
        worker_id=WorkerId(str(_WORKER_UUID)), draining=True
    )
    # Drain only marked the intent; nothing has been dispatched to the Worker yet.
    assert uow.servers.by_id[s.id].desired_state is DesiredState.STOPPED
    assert uow.servers.by_id[s.id].observed_state is ObservedState.RUNNING

    # Run a reconciler tick well past the grace window against the same fakes.
    now = _T0 + dt.timedelta(seconds=3600)
    cp = FakeControlPlane()
    clock = ServersFakeClock(now)
    reconciler = RunReconcilerTick(
        uow=uow,
        make_start_server=lambda: StartServer(
            uow=uow,
            control_plane=cp,
            clock=clock,
            jar_provisioner=FakeJarProvisioner(),
            store_generation=FakeStoreGenerationReader(),
            file_store=FakeFileStore(seed_eula=True),
        ),
        make_stop_server=lambda: StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=clock,
        ),
        control_plane=cp,
        store_generation=FakeStoreGenerationReader(),
        clock=clock,
        stop_refusals=StopDispatchRefusals(),
        unrecorded_stops=UnrecordedStops(),
        grace_seconds=60,
        held_start_grace_seconds=90,
        refused_stop_grace_seconds=30,
        restart_timeout_seconds=630,
        heartbeat_timeout_seconds=30,
        backoff_base_seconds=30,
        backoff_max_seconds=3600,
        listener_started_at=_T0,
    )
    await reconciler.tick()

    # The reconciler stopped the drain-marked server AND took the final snapshot,
    # both targeting the assigned Worker (the FR-WRK-5 promise the review's B1 said
    # was missing). Convergence also cleared the assignment. The control plane
    # records the server-domain WorkerId the reconciler dispatched to.
    server_worker = ServersWorkerId(_WORKER_UUID)
    assert ("stop", server_worker, s.id) in cp.dispatched
    assert ("snapshot", server_worker, s.id) in cp.dispatched
    assert uow.servers.by_id[s.id].assigned_worker_id is None
