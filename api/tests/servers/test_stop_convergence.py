"""Overlapping stop convergence for one server (issue #3491).

An operator stop of a still-assigned desired-stopped server skips the reconciler's
grace, so two snapshot-then-release flows for the same server can now meet: the
original stop's, another operator stop's, the reconciler's, and the late result of
an abandoned snapshot. The release's compare-and-set cannot tell whose snapshot
the hold is waiting on, so one flow's outcome must never release while another
flow's upload is still in flight. Each test holds one flow's final snapshot open,
drives a second flow into it, and pins that the second neither dispatches nor
releases. The flows are separate ``StopServer`` instances, each with its own unit
of work over one shared repository, as in production.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import uuid

import pytest

from mc_server_dashboard_api.fleet.adapters.control_plane import (
    ControlPlaneState,
    GrpcControlPlane,
)
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.domain.control_plane import (
    CommandResultCode,
    TransferFailureReason,
    WorkerNotConnectedError,
)
from mc_server_dashboard_api.fleet.domain.late_snapshot_sink import (
    LateSnapshotResultSink,
)
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters.control_plane import (
    FleetControlPlaneAdapter,
)
from mc_server_dashboard_api.servers.application.lifecycle import StopServer
from mc_server_dashboard_api.servers.application.reconciler import RunReconcilerTick
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.stop_dispatch_refusals import (
    StopDispatchRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    ControlPlane,
    UnavailableWorkerState,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    LifecycleTransitionConflictError,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from tests.fleet.fakes import FakeClock as FleetFakeClock
from tests.fleet.fakes import make_worker, register_rebuilt
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeServerRepository,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_LIFECYCLE_LOGGER = "mc_server_dashboard_api.servers.application.lifecycle"
_FOUND_RELEASED = (
    " (held retry: found the server already released, by an earlier attempt of "
    "this result or by another flow)"
)
_LONG_AGO = _NOW - dt.timedelta(hours=1)
_FAILED = CommandOutcome(
    status=CommandStatus.TRANSFER_FAILED, message="upload aborted by transfer bound"
)


class _HeldFirstSnapshot(FakeControlPlane):
    """The first snapshot stays in flight until ``finish``; later ones return OK."""

    def __init__(self, *, first: CommandOutcome) -> None:
        super().__init__()
        self._first = first
        self._gate = asyncio.Event()
        self.first_started = asyncio.Event()
        self._snapshots = 0

    def finish(self) -> None:
        self._gate.set()

    def snapshot_count(self) -> int:
        return [kind for kind, _, _ in self.dispatched].count("snapshot")

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self._snapshots += 1
        outcome = await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )
        if self._snapshots > 1:
            return outcome
        self.first_started.set()
        await self._gate.wait()
        return self._first


def _server(*, desired: DesiredState, observed: ObservedState) -> Server:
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
        observed_at=_LONG_AGO,
        assigned_worker_id=WorkerId(uuid.uuid4()),
        created_at=_LONG_AGO,
        updated_at=_LONG_AGO,
    )


def _stop_server(
    repo: FakeServerRepository, cp: ControlPlane, guard: StopConvergenceGuard
) -> StopServer:
    return StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=FakeUnitOfWork(servers=repo),
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_convergence=guard,
    )


def _assigned(repo: FakeServerRepository, server: Server) -> WorkerId | None:
    return repo.by_id[server.id].assigned_worker_id


async def test_second_operator_stop_refuses_while_the_first_snapshot_is_in_flight() -> (
    None
):
    # The first stop's snapshot fails (TRANSFER_FAILED, so the scratch stays). A
    # second stop would queue a live retry upload over that scratch behind it,
    # and the first stop's release would then land mid-upload. Refuse the second.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    guard = StopConvergenceGuard()
    cp = _HeldFirstSnapshot(first=_FAILED)
    first = asyncio.create_task(
        _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    await cp.first_started.wait()

    with pytest.raises(LifecycleTransitionConflictError):
        await _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )

    assert cp.snapshot_count() == 1
    assert _assigned(repo, server) == server.assigned_worker_id
    cp.finish()
    await first
    # The release is the first flow's, on its own (failed) snapshot outcome.
    assert _assigned(repo, server) is None


async def test_operator_stop_refuses_while_the_original_stop_snapshots() -> None:
    # The original stop confirmed and is still uploading its final snapshot; the
    # row already reads (stopped, stopped, assigned).
    server = _server(desired=DesiredState.RUNNING, observed=ObservedState.RUNNING)
    repo = FakeServerRepository()
    repo.seed(server)
    guard = StopConvergenceGuard()
    cp = _HeldFirstSnapshot(first=CommandOutcome(status=CommandStatus.OK))
    original = asyncio.create_task(
        _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    await cp.first_started.wait()

    with pytest.raises(LifecycleTransitionConflictError):
        await _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )

    assert cp.snapshot_count() == 1
    assert _assigned(repo, server) == server.assigned_worker_id
    cp.finish()
    await original
    assert _assigned(repo, server) is None


async def test_reconciler_skips_a_row_an_operator_stop_is_converging() -> None:
    # The row is past the reconciler's grace, so without the exclusion its tick
    # would run clear_stale_assignment and release over the operator's upload.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    guard = StopConvergenceGuard()
    cp = _HeldFirstSnapshot(first=_FAILED)
    clock = FakeClock(_NOW)
    refusals = StopDispatchRefusals()
    reconciler = RunReconcilerTick(
        uow=FakeUnitOfWork(servers=repo),
        make_start_server=lambda: pytest.fail("no start is owed"),
        make_stop_server=lambda: _stop_server(repo, cp, guard),
        control_plane=cp,
        store_generation=FakeStoreGenerationReader(),
        clock=clock,
        stop_refusals=refusals,
        unrecorded_stops=UnrecordedStops(),
        grace_seconds=60,
        held_start_grace_seconds=10,
        refused_stop_grace_seconds=5,
        restart_timeout_seconds=120,
        heartbeat_timeout_seconds=30,
        backoff_base_seconds=30,
        backoff_max_seconds=3600,
        listener_started_at=_LONG_AGO,
    )
    operator = asyncio.create_task(
        _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    await cp.first_started.wait()

    await reconciler.tick()

    assert cp.snapshot_count() == 1
    assert _assigned(repo, server) == server.assigned_worker_id
    # Skipped, not failed: no backoff is armed for the row.
    assert server.id not in reconciler._attempts
    cp.finish()
    await operator
    assert _assigned(repo, server) is None


async def test_late_result_does_not_release_while_another_flow_snapshots() -> None:
    # An earlier snapshot was abandoned (timed out), leaving the row held. An
    # operator stop is now uploading its own retry when the abandoned snapshot's
    # late result arrives: only the operator flow's outcome may release.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    guard = StopConvergenceGuard()
    cp = _HeldFirstSnapshot(first=CommandOutcome(status=CommandStatus.OK))
    operator = asyncio.create_task(
        _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    await cp.first_started.wait()
    assert server.assigned_worker_id is not None

    await _stop_server(repo, cp, guard).clear_assignment_after_late_snapshot(
        server_id=server.id,
        worker_id=server.assigned_worker_id,
        outcome=CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED,
            message="upload aborted by transfer bound",
        ),
    )

    assert _assigned(repo, server) == server.assigned_worker_id
    cp.finish()
    await operator
    assert _assigned(repo, server) is None


async def test_late_result_releases_when_no_flow_is_converging() -> None:
    # The exclusion only defers to a flow in flight; with none, the late result
    # still releases the held row at once (issue #891).
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    guard = StopConvergenceGuard()
    assert server.assigned_worker_id is not None

    await _stop_server(
        repo, FakeControlPlane(), guard
    ).clear_assignment_after_late_snapshot(
        server_id=server.id,
        worker_id=server.assigned_worker_id,
        outcome=CommandOutcome(status=CommandStatus.OK),
    )

    assert _assigned(repo, server) is None
    assert not guard.in_flight(server.id)


class _HeldFirstClear(FakeServerRepository):
    """The first assignment clear waits on ``finish``; later ones run at once."""

    def __init__(self) -> None:
        super().__init__()
        self._gate = asyncio.Event()
        self.first_started = asyncio.Event()
        self.first_done = asyncio.Event()
        self._clears = 0

    def finish(self) -> None:
        self._gate.set()

    async def clear_assignment_after_final_snapshot(
        self, server_id: ServerId, worker_id: WorkerId, *, retry: bool = False
    ) -> bool:
        self._clears += 1
        if self._clears > 1:
            return await super().clear_assignment_after_final_snapshot(
                server_id, worker_id, retry=retry
            )
        self.first_started.set()
        await self._gate.wait()
        cleared = await super().clear_assignment_after_final_snapshot(
            server_id, worker_id, retry=retry
        )
        self.first_done.set()
        return cleared


async def test_retry_refuses_while_a_cancelled_callers_release_is_running() -> None:
    # Stop A's final snapshot failed (scratch retained) and A is inside its
    # shielded assignment clear when its caller is cancelled. The clear keeps
    # running, so a retry B that uploaded now would have the assignment released
    # under its upload. B must be refused until A's release has landed.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.RUNNING)
    repo = _HeldFirstClear()
    repo.seed(server)
    guard = StopConvergenceGuard()
    cp = FakeControlPlane(outcomes={"snapshot": _FAILED})
    first = asyncio.create_task(
        _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    await repo.first_started.wait()
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first

    with pytest.raises(LifecycleTransitionConflictError):
        await _stop_server(repo, cp, guard)(
            community_id=server.community_id, server_id=server.id
        )

    assert [k for k, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert _assigned(repo, server) == server.assigned_worker_id
    repo.finish()
    await repo.first_done.wait()
    await asyncio.sleep(0)  # let the shielded task's done-callback run
    assert _assigned(repo, server) is None
    assert not guard.in_flight(server.id)


class _Worker:
    """One connected Worker behind the real control-plane state and adapter.

    The final-snapshot commands the flows dispatch land on its outbound queue,
    and its late results go through the state's real late-result routing into a
    ``StopServer`` sharing the flows' repository and guard, as the production
    sink does.
    """

    def __init__(
        self,
        repo: FakeServerRepository,
        server: Server,
        *,
        snapshot_timeout_seconds: float | None = None,
    ) -> None:
        assert server.assigned_worker_id is not None
        self.fleet_id = FleetWorkerId(str(server.assigned_worker_id.value))
        self.registry = InMemoryWorkerRegistry(
            clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
        )
        self.session = register_rebuilt(
            self.registry, make_worker(worker_id=self.fleet_id.value, at=_NOW)
        )
        self.state = ControlPlaneState(late_snapshot_sink=_Sink(self, repo))
        self.queue = self.state.open_session(self.fleet_id, self.session)
        self.guard = StopConvergenceGuard(
            outstanding=lambda sid: self.state.final_snapshot_outstanding(
                str(sid.value)
            )
        )
        self.cp = FleetControlPlaneAdapter(
            registry=self.registry,
            control_plane=GrpcControlPlane(
                self.state, clock=FleetFakeClock(_NOW), timeout_seconds=30
            ),
            data_plane_base_url="http://data-plane.test",
            worker_credential="test-credential",
            hydrate_timeout_seconds=30,
            snapshot_timeout_seconds=snapshot_timeout_seconds,
        )

    async def next_command(self) -> str:
        message = await asyncio.wait_for(self.queue.get(), timeout=1)
        return message.correlation_id

    async def report_failed(self, command_id: str) -> None:
        await self.state.resolve(
            command_id,
            self.fleet_id,
            pb.CommandResult(
                success=False,
                error=pb.CommandError(code=pb.COMMAND_ERROR_CODE_TRANSFER_FAILED),
            ),
            received_at=_NOW,
        )

    async def report_ok(self, command_id: str, *, retry: bool = False) -> None:
        await self.state.resolve(
            command_id,
            self.fleet_id,
            pb.CommandResult(success=True),
            retry=retry,
            received_at=_NOW,
        )

    def reconnect(self) -> None:
        """The Worker opens a new session that replaces (and outlives) the old one."""

        self.session = self.registry.register(
            make_worker(worker_id=self.fleet_id.value, at=_NOW)
        )
        self.queue = self.state.open_session(self.fleet_id, self.session)

    def disconnect(self) -> None:
        self.registry.mark_disconnected(self.fleet_id, self.session)
        self.state.fail_worker_pending(
            self.fleet_id, self.session, WorkerNotConnectedError(self.fleet_id.value)
        )


class _Sink(LateSnapshotResultSink):
    def __init__(self, worker: _Worker, repo: FakeServerRepository) -> None:
        self._worker = worker
        self._repo = repo

    async def clear_held_assignment_on_late_snapshot(
        self,
        *,
        server_id: str,
        worker_id: str,
        code: CommandResultCode,
        message: str | None,
        transfer_failure_reason: TransferFailureReason,
        received_at: dt.datetime,
        retry: bool = False,
        hold: dt.datetime | None = None,
    ) -> None:
        await _stop_server(
            self._repo, self._worker.cp, self._worker.guard
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(uuid.UUID(server_id)),
            worker_id=WorkerId(uuid.UUID(worker_id)),
            outcome=CommandOutcome(
                status=CommandStatus(code.value),
                message=message or "",
                answered_at=received_at,
            ),
            retry=retry,
            hold=hold,
        )


async def _abandon_a_final_snapshot(
    repo: FakeServerRepository, server: Server, worker: _Worker
) -> str:
    """Run a stop until its final snapshot is delivered, then cancel its caller."""

    caller = asyncio.create_task(
        _stop_server(repo, worker.cp, worker.guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    command_id = await worker.next_command()
    caller.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await caller
    return command_id


async def test_retry_refuses_while_an_abandoned_final_snapshot_is_outstanding() -> None:
    # Stop A's caller is abandoned after its final snapshot reached the Worker, so
    # no caller holds the claim. A retry B allowed to upload now could be released
    # under by A's late result (the Worker may start B's retry over A's retained
    # scratch before the API consumes A's result), so B is refused without
    # dispatching. Then A's own late result, with nothing else in flight, releases.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    worker = _Worker(repo, server)
    abandoned = await _abandon_a_final_snapshot(repo, server, worker)

    with pytest.raises(LifecycleTransitionConflictError):
        await asyncio.wait_for(
            _stop_server(repo, worker.cp, worker.guard)(
                community_id=server.community_id, server_id=server.id
            ),
            timeout=1,
        )

    assert worker.queue.empty()  # B dispatched nothing
    assert _assigned(repo, server) == server.assigned_worker_id
    await worker.report_failed(abandoned)
    assert _assigned(repo, server) is None


async def test_a_lost_final_snapshot_result_still_converges() -> None:
    # Stop A is abandoned and its result never arrives: the Worker's session ends
    # instead. While the snapshot is outstanding the reconciler leaves the row
    # alone; once the session's end drops the record, its stale-stop arm releases,
    # a grace after the session ended (issue #3963).
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    worker = _Worker(repo, server)
    clock = FakeClock(_NOW)
    reconciler = RunReconcilerTick(
        uow=FakeUnitOfWork(servers=repo),
        make_start_server=lambda: pytest.fail("no start is owed"),
        make_stop_server=lambda: _stop_server(repo, worker.cp, worker.guard),
        control_plane=worker.cp,
        store_generation=FakeStoreGenerationReader(),
        clock=clock,
        stop_refusals=StopDispatchRefusals(),
        unrecorded_stops=UnrecordedStops(),
        grace_seconds=60,
        held_start_grace_seconds=10,
        refused_stop_grace_seconds=5,
        restart_timeout_seconds=120,
        heartbeat_timeout_seconds=30,
        backoff_base_seconds=30,
        backoff_max_seconds=3600,
        listener_started_at=_LONG_AGO,
    )
    await _abandon_a_final_snapshot(repo, server, worker)

    await asyncio.wait_for(reconciler.tick(), timeout=1)
    assert worker.queue.empty()
    assert _assigned(repo, server) == server.assigned_worker_id

    worker.disconnect()
    await asyncio.wait_for(reconciler.tick(), timeout=1)
    assert _assigned(repo, server) == server.assigned_worker_id

    clock.set(_NOW + dt.timedelta(seconds=60))
    await asyncio.wait_for(reconciler.tick(), timeout=1)
    assert _assigned(repo, server) is None


def _ticker(
    repo: FakeServerRepository, worker: _Worker, *, now: dt.datetime = _NOW
) -> RunReconcilerTick:
    return RunReconcilerTick(
        uow=FakeUnitOfWork(servers=repo),
        make_start_server=lambda: pytest.fail("no start is owed"),
        make_stop_server=lambda: _stop_server(repo, worker.cp, worker.guard),
        control_plane=worker.cp,
        store_generation=FakeStoreGenerationReader(),
        clock=FakeClock(now),
        stop_refusals=StopDispatchRefusals(),
        unrecorded_stops=UnrecordedStops(),
        grace_seconds=60,
        held_start_grace_seconds=10,
        refused_stop_grace_seconds=5,
        restart_timeout_seconds=120,
        heartbeat_timeout_seconds=30,
        backoff_base_seconds=30,
        backoff_max_seconds=3600,
        listener_started_at=_LONG_AGO,
    )


async def test_reconnect_before_the_old_callers_timeout_does_not_hold_for_good() -> (
    None
):
    # Stop A's final snapshot is in flight when the Worker reconnects, and the new
    # session stays up. Its old session can never answer, so the snapshot must
    # not stay outstanding past A's deadline: the row has to converge without
    # another reconnect. A keeps the row, since the Worker is back with the
    # working set (issue #3963), and the next final snapshot, sent on the new
    # session, releases it.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    worker = _Worker(repo, server, snapshot_timeout_seconds=0.05)
    caller = asyncio.create_task(
        _stop_server(repo, worker.cp, worker.guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    await worker.next_command()

    worker.reconnect()
    with pytest.raises(WorkerUnavailableError) as excinfo:
        await asyncio.wait_for(caller, timeout=1)
    assert excinfo.value.worker_state is UnavailableWorkerState.NOT_CONNECTED
    assert not worker.guard.in_flight(server.id)
    assert _assigned(repo, server) == server.assigned_worker_id

    tick = asyncio.create_task(_ticker(repo, worker).tick())
    await worker.report_ok(await worker.next_command())
    await asyncio.wait_for(tick, timeout=1)

    assert not worker.guard.in_flight(server.id)
    assert _assigned(repo, server) is None


async def test_reconnect_before_the_old_callers_cancellation_does_not_hold() -> None:
    # As above, but A's caller is cancelled after the reconnect. A later operator
    # stop then converges the row on the new session, whose own outstanding
    # snapshot still refuses a further stop until its result arrives.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = FakeServerRepository()
    repo.seed(server)
    worker = _Worker(repo, server)
    first = asyncio.create_task(
        _stop_server(repo, worker.cp, worker.guard)(
            community_id=server.community_id, server_id=server.id
        )
    )
    await worker.next_command()
    worker.reconnect()
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert _assigned(repo, server) == server.assigned_worker_id

    retry = await _abandon_a_final_snapshot(repo, server, worker)
    with pytest.raises(LifecycleTransitionConflictError):
        await _stop_server(repo, worker.cp, worker.guard)(
            community_id=server.community_id, server_id=server.id
        )
    assert worker.queue.empty()
    assert _assigned(repo, server) == server.assigned_worker_id

    await worker.report_ok(retry)
    assert _assigned(repo, server) is None
    assert not worker.guard.in_flight(server.id)


@pytest.mark.parametrize("entry", ["operator", "reconciler"])
async def test_a_reconnect_that_retires_a_stops_final_snapshot_keeps_the_row(
    entry: str,
) -> None:
    # The Worker answers the stop, then reconnects while the stop's final
    # snapshot is in flight. The new session retires the old one's commands, so
    # the snapshot fails though the Worker is back with the working set (issue
    # #3981). The row is kept, and the reconciler's final snapshot on the new
    # session releases it. An operator's stop answers with the server stopped;
    # the reconciler's replay (a drain's, say) raises.
    server = _server(
        desired=DesiredState.RUNNING if entry == "operator" else DesiredState.STOPPED,
        observed=ObservedState.RUNNING,
    )
    repo = FakeServerRepository()
    repo.seed(server)
    worker = _Worker(repo, server)
    stop = _stop_server(repo, worker.cp, worker.guard)
    caller = asyncio.create_task(
        stop(community_id=server.community_id, server_id=server.id)
        if entry == "operator"
        else stop.redispatch_stop(community_id=server.community_id, server_id=server.id)
    )
    await worker.report_ok(await worker.next_command())  # the stop
    await worker.next_command()  # its final snapshot, never answered

    worker.reconnect()
    if entry == "operator":
        result = await asyncio.wait_for(caller, timeout=1)
        assert result.observed_state is ObservedState.STOPPED
        assert result.assigned_worker_id == server.assigned_worker_id
    else:
        with pytest.raises(WorkerUnavailableError) as excinfo:
            await asyncio.wait_for(caller, timeout=1)
        assert excinfo.value.worker_state is UnavailableWorkerState.NOT_CONNECTED
    assert not worker.guard.in_flight(server.id)
    assert _assigned(repo, server) == server.assigned_worker_id

    # A grace after the stop recorded the server stopped.
    tick = asyncio.create_task(
        _ticker(repo, worker, now=_NOW + dt.timedelta(seconds=60)).tick()
    )
    await worker.report_ok(await worker.next_command())
    await asyncio.wait_for(tick, timeout=1)

    assert not worker.guard.in_flight(server.id)
    assert _assigned(repo, server) is None


class _FailingClears(FakeServerRepository):
    """Each assignment clear raises the next of ``errors`` before it writes."""

    def __init__(self, *errors: type[Exception]) -> None:
        super().__init__()
        self._errors = list(errors)

    async def clear_assignment_after_final_snapshot(
        self, server_id: ServerId, worker_id: WorkerId, *, retry: bool = False
    ) -> bool:
        if self._errors:
            raise self._errors.pop(0)("scripted write failure")
        return await super().clear_assignment_after_final_snapshot(
            server_id, worker_id, retry=retry
        )


async def test_a_held_retry_of_a_late_result_releases_at_once() -> None:
    # Issue #4023: the release a late final-snapshot result drives fails because
    # the database is down, so the servicer holds the result and retries it in
    # place (issue #3614). The retry must apply the release at once, rather than
    # leave the row to the reconciler's grace. Meanwhile the server is not in
    # flight: its snapshot has settled, so nothing is outstanding.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = _FailingClears(ConnectionRefusedError)
    repo.seed(server)
    worker = _Worker(repo, server)
    abandoned = await _abandon_a_final_snapshot(repo, server, worker)

    with pytest.raises(ConnectionRefusedError):
        await worker.report_failed(abandoned)
    assert not worker.guard.in_flight(server.id)
    assert _assigned(repo, server) == server.assigned_worker_id

    await worker.report_failed(abandoned)  # the held retry

    assert _assigned(repo, server) is None


@pytest.mark.parametrize(
    "errors",
    [[RuntimeError], [ConnectionRefusedError, RuntimeError]],
    ids=["first_attempt", "held_retry"],
)
async def test_a_late_result_whose_release_fails_otherwise_is_dropped(
    errors: list[type[Exception]],
) -> None:
    # A release that fails with an error that is not an outage is dropped, with
    # the late result, on a first attempt or on a held retry: the servicer does
    # not hold it, so its record goes too. The server is then not in flight, the
    # reconciler converges the row (issue #3441), and the result applies nothing
    # if it is delivered again.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = _FailingClears(*errors)
    repo.seed(server)
    worker = _Worker(repo, server)
    abandoned = await _abandon_a_final_snapshot(repo, server, worker)

    for error in errors:
        with pytest.raises(error):
            await worker.report_failed(abandoned)

    assert not worker.guard.in_flight(server.id)
    await worker.report_failed(abandoned)
    assert _assigned(repo, server) == server.assigned_worker_id


class _ReleasedThenLost(FakeServerRepository):
    """The first assignment clear lands, then fails as an outage: its commit
    applied, and its answer was lost with the connection."""

    def __init__(self) -> None:
        super().__init__()
        self._lost = False

    async def clear_assignment_after_final_snapshot(
        self, server_id: ServerId, worker_id: WorkerId, *, retry: bool = False
    ) -> bool:
        cleared = await super().clear_assignment_after_final_snapshot(
            server_id, worker_id, retry=retry
        )
        if not self._lost:
            self._lost = True
            raise ConnectionResetError("connection was closed mid-operation")
        return cleared


def _late_releases(caplog: pytest.LogCaptureFixture, server: Server) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == _LIFECYCLE_LOGGER
        and "released worker " in r.getMessage()
        and str(server.id.value) in r.getMessage()
    ]


@pytest.mark.parametrize(
    ("retry", "releases"), [(True, 1), (False, 0)], ids=["held_retry", "no_retry"]
)
async def test_a_late_result_finding_its_release_made_announces_it_only_on_retry(
    caplog: pytest.LogCaptureFixture, retry: bool, releases: int
) -> None:
    # Issue #4062: the release committed, but its answer was lost with the
    # connection, so the attempt failed as an outage and logged nothing. Its held
    # retry finds the row already released, and still releases it, which
    # announces the release and logs it, once. A delivery that is no retry finds
    # nothing to do, as before.
    caplog.set_level(logging.INFO, logger=_LIFECYCLE_LOGGER)
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = _ReleasedThenLost()
    repo.seed(server)
    worker = _Worker(repo, server)
    abandoned = await _abandon_a_final_snapshot(repo, server, worker)
    with pytest.raises(ConnectionResetError):
        await worker.report_ok(abandoned)
    assert _assigned(repo, server) is None
    assert _late_releases(caplog, server) == []

    await worker.report_ok(abandoned, retry=retry)

    lines = _late_releases(caplog, server)
    assert len(lines) == releases
    # The retry did not make the release it logs, and the line says so.
    assert all(line.endswith(_FOUND_RELEASED) for line in lines)
    assert _assigned(repo, server) is None


@pytest.mark.parametrize("succeeded", [True, False], ids=["succeeded", "failed"])
async def test_a_held_retry_finding_the_row_released_says_so(
    caplog: pytest.LogCaptureFixture, succeeded: bool
) -> None:
    # Issue #4062: a retry that finds the server already released did not make
    # the release it logs, for a successful or a failed result alike: its
    # earlier attempt or another flow did. Its release line says so.
    caplog.set_level(logging.INFO, logger=_LIFECYCLE_LOGGER)
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    assert server.assigned_worker_id is not None
    repo = FakeServerRepository()
    repo.seed(server)
    repo.by_id[server.id].assigned_worker_id = None

    await _stop_server(
        repo, FakeControlPlane(), StopConvergenceGuard()
    ).clear_assignment_after_late_snapshot(
        server_id=server.id,
        worker_id=server.assigned_worker_id,
        outcome=(
            CommandOutcome(status=CommandStatus.OK)
            if succeeded
            else CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED,
                message="upload aborted by transfer bound",
            )
        ),
        retry=True,
    )

    [line] = _late_releases(caplog, server)
    assert line.endswith(_FOUND_RELEASED)


async def test_a_held_retry_leaves_a_row_another_worker_holds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Issue #4062: a retry also takes an unassigned row as released, and no
    # other. The retried late result finds the server held at (stopped,
    # stopped) by another Worker, whose release waits on that Worker's own final
    # snapshot: that Worker keeps the row, and nothing is logged.
    caplog.set_level(logging.INFO, logger=_LIFECYCLE_LOGGER)
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    holder = server.assigned_worker_id
    repo = FakeServerRepository()
    repo.seed(server)

    await _stop_server(
        repo, FakeControlPlane(), StopConvergenceGuard()
    ).clear_assignment_after_late_snapshot(
        server_id=server.id,
        worker_id=WorkerId(uuid.uuid4()),
        outcome=CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED,
            message="upload aborted by transfer bound",
        ),
        retry=True,
    )

    assert _assigned(repo, server) == holder
    assert _late_releases(caplog, server) == []


async def test_a_duplicate_late_result_does_not_release_a_later_hold() -> None:
    # A late result applies its release once. After its held retry has released
    # the row, a duplicate of the result must not release the next hold of the
    # server on the same Worker: that hold waits on a later snapshot.
    server = _server(desired=DesiredState.STOPPED, observed=ObservedState.STOPPED)
    repo = _FailingClears(ConnectionRefusedError)
    repo.seed(server)
    worker = _Worker(repo, server)
    abandoned = await _abandon_a_final_snapshot(repo, server, worker)
    with pytest.raises(ConnectionRefusedError):
        await worker.report_failed(abandoned)
    await worker.report_failed(abandoned)  # the held retry
    assert _assigned(repo, server) is None

    repo.by_id[server.id].assigned_worker_id = server.assigned_worker_id
    await worker.report_failed(abandoned)

    assert _assigned(repo, server) == server.assigned_worker_id
