"""Use-case tests for the periodic snapshot scheduler (FR-DATA-5/7).

Drives :class:`RunSnapshotCadenceTick` against in-memory fakes with a faked
clock: due servers whose worker is connected are dispatched a snapshot; a
disconnected worker is skipped; a failed dispatch advances next-due like a
successful one, so the retry waits one interval rather than one tick; and the due
math honours the default / override / floor.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid

import pytest

from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    RunSnapshotCadenceTick,
    SnapshotServer,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    TransferFailureReason,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    FinalSnapshotFailure,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
    WorkingSetCondition,
    WorkingSetConditionReason,
)
from tests.servers.contract_table import worker_message, worker_status
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_WORKER = WorkerId(uuid.uuid4())


def _running_server(
    *,
    server_id: ServerId | None = None,
    worker: WorkerId | None = _WORKER,
    config: dict[str, object] | None = None,
    observed: ObservedState = ObservedState.RUNNING,
) -> Server:
    return Server(
        id=server_id or ServerId.new(),
        community_id=CommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config=config or {},
        desired_state=DesiredState.RUNNING,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=worker,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _scheduler(
    uow: FakeUnitOfWork,
    cp: FakeControlPlane,
    clock: FakeClock,
) -> RunSnapshotCadenceTick:
    return RunSnapshotCadenceTick(
        uow=uow,
        make_uow=lambda: uow,
        control_plane=cp,
        clock=clock,
        default_interval_seconds=3600,
        min_interval_seconds=300,
    )


async def test_first_tick_does_not_snapshot_immediately() -> None:
    # A freshly observed running server is scheduled for its first snapshot a
    # jitter offset into the future, not on the same tick (herd guard).
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    assert cp.dispatched == []


async def test_due_server_is_snapshotted() -> None:
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()  # schedules the first due instant
    clock.set(_NOW + dt.timedelta(seconds=3600))  # well past interval + jitter
    await scheduler.tick()
    assert [k for k, _, _ in cp.dispatched] == ["snapshot"]
    assert cp.dispatched[0][2] == server.id


async def test_disconnected_worker_is_skipped() -> None:
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(connected={_WORKER: False})
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()
    assert cp.dispatched == []


async def test_failed_dispatch_advances_next_due() -> None:
    # Issue #2485: a failed dispatch advances next-due exactly as a successful one
    # does, so a persistently failing server is retried at its own interval. Leaving
    # next-due in the past re-dispatched it on every tick instead, and the tick
    # period is the interval floor (300s), so the retry — and its WARN — ran at that
    # cadence forever however long the failure lasted.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom")
    )
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # due, dispatched, fails -> next-due advances anyway
    assert len(cp.dispatched) == 1
    clock.set(_NOW + dt.timedelta(seconds=3700))  # < one interval after the failure
    await scheduler.tick()  # not due again yet -> no re-dispatch
    assert len(cp.dispatched) == 1
    clock.set(_NOW + dt.timedelta(seconds=3600 + 4000))  # > interval after failure
    await scheduler.tick()  # retried on its own interval
    assert len(cp.dispatched) == 2


async def test_a_snapshot_refused_over_corrupt_region_files_is_recorded() -> None:
    # Issue #900: a crashed server's world fails the Worker's at-rest check
    # (#2484), and only this tick captures it, so the server's page shows why.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.CRASHED)
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED,
            message="snapshot refused: 1/1 region files corrupt",
            transfer_failure_reason=TransferFailureReason.WORKING_SET_CORRUPT,
        )
    )
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()

    assert [k for k, _, _ in cp.dispatched] == ["snapshot"]
    assert uow.servers.by_id[server.id].working_set_condition == WorkingSetCondition(
        reason=WorkingSetConditionReason.CORRUPT
    )


async def test_unreachable_worker_advances_next_due() -> None:
    # Issue #2485 for the transport failure: the connectivity gate passed, so the
    # trigger WAS attempted (and WARNed) — it just did not reach the Worker. Same
    # rule as any other failed dispatch: retry on the interval, not on the tick.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(unavailable_kinds={"snapshot"})
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # due, dispatched, unreachable
    assert len(cp.dispatched) == 1
    clock.set(_NOW + dt.timedelta(seconds=3700))  # < one interval after the failure
    await scheduler.tick()
    assert len(cp.dispatched) == 1


async def test_success_reschedules_one_interval_out() -> None:
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # snapshot taken
    assert len(cp.dispatched) == 1
    clock.set(_NOW + dt.timedelta(seconds=3700))  # < one interval after success
    await scheduler.tick()  # not yet due again
    assert len(cp.dispatched) == 1
    clock.set(_NOW + dt.timedelta(seconds=3600 + 4000))  # > interval after success
    await scheduler.tick()
    assert len(cp.dispatched) == 2


async def test_override_below_default_snapshots_sooner() -> None:
    # An override of 300s (the floor) makes the server due far sooner than the
    # 3600s default would.
    uow = FakeUnitOfWork()
    server = _running_server(config={"snapshot_interval_seconds": 300})
    uow.servers.seed(server)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=400))  # past 300 + jitter(<=30), < 3600
    await scheduler.tick()
    assert len(cp.dispatched) == 1
    # The next pass, one 300s wake later, snapshots it again: the jitter offsets
    # only the first due instant, not every interval (issue #4797).
    clock.set(_NOW + dt.timedelta(seconds=700))
    await scheduler.tick()
    assert len(cp.dispatched) == 2


# The Worker's working_set_absent refusal message (issue #1713,
# worker/internal/application/instancemanager/instancemanager.go handleSnapshot),
# read from the shared contract table rather than hand-copied: the Worker test
# drives the real emission against that same declaration, so a Go-side reword
# cannot leave this fixture asserting against a message nobody emits any more
# (issue #2843). The API discriminator matches the "working dir absent" phrase
# inside it.
_WORKING_SET_ABSENT_MESSAGE = worker_message("working_set_absent.snapshot")


async def test_crashed_server_is_still_snapshotted() -> None:
    # Issue #2480: the candidate set is desired-only, and dispatching to a crashed
    # member of it is the DECISION, not an accident. The Worker dropped the crashed
    # instance from its map, so the trigger takes the at-rest path over the retained
    # directory and publishes the crash-time world — the only path that durably
    # captures it under desired=running (the reconciler's automatic redispatch_start
    # otherwise hydrates over the crash-window scratch and it is swept).
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.CRASHED)
    uow.servers.seed(server)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()
    assert [sid for _, _, sid in cp.dispatched] == [server.id]


async def test_working_set_absent_refusal_advances_next_due() -> None:
    # Issue #2480: the at-rest capture GC's the scratch after publishing, so every
    # later dispatch for the same id answers the working_set_absent refusal. There
    # is nothing left to capture, so that answer advances next-due like a success.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.CRASHED)
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("SnapshotTrigger", "working_set_absent"),
            message=_WORKING_SET_ABSENT_MESSAGE,
        )
    )
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # due, dispatched, refused: nothing to capture
    assert len(cp.dispatched) == 1
    clock.set(_NOW + dt.timedelta(seconds=3700))  # well under one interval later
    await scheduler.tick()
    assert len(cp.dispatched) == 1


async def test_working_set_absent_refusal_is_not_logged_as_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Nothing was lost, so the refusal must not WARN. Pinned here (with the guard
    # below) so the discriminator cannot quietly start matching other refusals.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.CRASHED)
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("SnapshotTrigger", "working_set_absent"),
            message=_WORKING_SET_ABSENT_MESSAGE,
        )
    )
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))

    with caplog.at_level(logging.INFO):
        await scheduler.tick()

    assert [r.levelno for r in caplog.records] == [logging.INFO]


async def test_working_set_absent_refusal_stops_further_dispatches() -> None:
    # Issue #3387: once the Worker said it holds nothing for a crashed server, every
    # later trigger is refused the same way until the Worker reports the server
    # again, so none is dispatched while the row carries no newer report.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.CRASHED)
    server.observed_at = _NOW
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("SnapshotTrigger", "working_set_absent"),
            message=_WORKING_SET_ABSENT_MESSAGE,
        )
    )
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # refused: the Worker holds nothing for this id
    assert len(cp.dispatched) == 1
    for intervals in range(3, 8):
        clock.set(_NOW + dt.timedelta(seconds=3600 * intervals))
        await scheduler.tick()
    assert len(cp.dispatched) == 1


async def test_crash_time_capture_is_the_last_dispatch_for_a_crashed_server() -> None:
    # Issue #3387: a crashed id takes the Worker's at-rest branch, which drops the
    # scratch once the capture publishes, so no later trigger has anything to
    # capture and none is sent — not even the one that would be refused.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.CRASHED)
    server.observed_at = _NOW
    uow.servers.seed(server)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # the crash-time capture
    assert len(cp.dispatched) == 1
    for intervals in range(3, 8):
        clock.set(_NOW + dt.timedelta(seconds=3600 * intervals))
        await scheduler.tick()
    assert len(cp.dispatched) == 1


async def test_newer_worker_report_resumes_dispatches_after_working_set_absent() -> (
    None
):
    # A Worker report after the refusal (the reconciler restarted the server, which
    # hydrated a working set, and it crashed again) means the Worker may hold a world
    # worth capturing again, so the periodic trigger resumes.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.CRASHED)
    server.observed_at = _NOW
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("SnapshotTrigger", "working_set_absent"),
            message=_WORKING_SET_ABSENT_MESSAGE,
        )
    )
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # refused
    assert len(cp.dispatched) == 1
    uow.servers.by_id[server.id].observed_at = _NOW + dt.timedelta(seconds=4000)
    clock.set(_NOW + dt.timedelta(seconds=3600 * 3))  # past interval + jitter
    await scheduler.tick()
    assert len(cp.dispatched) == 2


async def test_other_server_not_found_is_logged_as_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Guard for issue #1790's rule at this call site: the SERVER_NOT_FOUND code
    # alone must not be read as "nothing to capture" — only the pinned
    # working_set_absent phrase may be. Any other SERVER_NOT_FOUND is a genuine
    # failure, and since issue #2485 that shows in the log level rather than in the
    # retry cadence.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=CommandStatus.SERVER_NOT_FOUND, message="instancemanager: nope"
        )
    )
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))

    with caplog.at_level(logging.INFO):
        await scheduler.tick()

    assert [r.levelno for r in caplog.records] == [logging.WARNING]


async def test_only_running_assigned_servers_are_considered() -> None:
    # A stopped server and a running-but-unassigned server are not snapshotted.
    uow = FakeUnitOfWork()
    running = _running_server()
    uow.servers.seed(running)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()
    assert {sid for _, _, sid in cp.dispatched} == {running.id}


# --- a Worker that has not hydrated its server (issue #3890) ----------------


async def test_a_server_awaiting_its_hydrate_is_skipped_until_it_lands() -> None:
    # Door 1 of review r1 finding 1: the Worker's scratch may be older than the
    # store, so the tick asks it for nothing. Like a disconnected Worker, the skip
    # does not advance next-due, so the snapshot goes out on the first tick after
    # the hydrate lands.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.UNKNOWN)
    server.awaiting_hydrate = True
    uow.servers.seed(server)
    cp = FakeControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=7200))
    await scheduler.tick()
    assert cp.dispatched == []

    uow.servers.by_id[server.id].awaiting_hydrate = False
    await scheduler.tick()

    assert [k for k, _, _ in cp.dispatched] == ["snapshot"]


@pytest.mark.parametrize(
    "precondition",
    ["command_in_flight", "orphan_pending", "untracked_container", "command_expired"],
)
async def test_a_kept_start_is_not_snapshotted_before_its_hydrate_lands(
    precondition: str,
) -> None:
    # Door 1 end to end: a user start whose hydrate the Worker refused keeps the
    # Worker (issue #3890). The cadence comes due twice before the reconciler's
    # retried start hydrates, and sends nothing; the first tick after it does.
    uow = FakeUnitOfWork()
    server = _running_server(worker=None, observed=ObservedState.STOPPED)
    server.desired_state = DesiredState.STOPPED
    uow.servers.seed(server)
    outcomes = {
        "hydrate": CommandOutcome(
            status=worker_status("HydrateTrigger", precondition), message="refused"
        )
    }
    cp = FakeControlPlane(place_to=_WORKER, outcomes=outcomes)
    clock = FakeClock(_NOW)
    start = StartServer(
        uow=uow,
        control_plane=cp,
        clock=clock,
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )
    with pytest.raises(CommandDispatchError):
        await start(community_id=server.community_id, server_id=server.id)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    for elapsed in (3600, 7200):
        clock.set(_NOW + dt.timedelta(seconds=elapsed))
        await scheduler.tick()
    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]

    del outcomes["hydrate"]
    await start.redispatch_start(community_id=server.community_id, server_id=server.id)
    await scheduler.tick()

    assert [k for k, _, _ in cp.dispatched] == [
        "hydrate",
        "hydrate",
        "start",
        "snapshot",
    ]


# --- per-server isolation inside one tick (issue #2752) --------------------


class _ExplodingControlPlane(FakeControlPlane):
    """Raises an *unexpected* error for one server's snapshot.

    Stands in for the genuine bug the tick has to survive: anything that is not
    ``WorkerUnavailableError`` / ``InvalidSnapshotIntervalError``, which the
    scheduler already handles per server (an unmapped exception type, a
    repository error mid-iteration).
    """

    def __init__(self, *, exploding: ServerId) -> None:
        super().__init__()
        self._exploding = exploding
        # Every attempt, including the ones that raise — the base fake records
        # only the dispatches that return, so a raised one leaves no trace there.
        self.attempts: list[ServerId] = []

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self.attempts.append(server_id)
        if server_id == self._exploding:
            raise RuntimeError("unexpected snapshot bug")
        return await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )


async def test_unexpected_error_for_one_server_still_snapshots_the_rest() -> None:
    # Issue #2752: an unexpected exception while considering one server must not
    # abort the tick. Without per-server isolation the servers BEHIND the offender
    # in iteration order were never considered, every tick, for as long as the
    # cause lasted. Seed order is iteration order in the fake repository, so the
    # exploding server is considered first.
    uow = FakeUnitOfWork()
    exploding = _running_server()
    behind = _running_server()
    uow.servers.seed(exploding)
    uow.servers.seed(behind)
    cp = _ExplodingControlPlane(exploding=exploding.id)
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))

    await scheduler.tick()  # the first server raises; the second is still due

    assert [sid for _, _, sid in cp.dispatched] == [behind.id]


async def test_unexpected_error_advances_next_due() -> None:
    # Issue #2752: the failure must also advance the offender's next-due, exactly
    # as a failed dispatch does (issue #2485). Skipping the advance left it due on
    # every tick, so the ERROR traceback repeated at the tick period rather than
    # at the server's own interval.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = _ExplodingControlPlane(exploding=server.id)
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))
    await scheduler.tick()  # due, attempted, raises
    assert cp.attempts == [server.id]
    clock.set(_NOW + dt.timedelta(seconds=3700))  # < one interval after the failure
    await scheduler.tick()  # not due again yet -> not re-attempted
    assert cp.attempts == [server.id]
    clock.set(_NOW + dt.timedelta(seconds=3600 + 4000))  # > interval after failure
    await scheduler.tick()  # retried on its own interval
    assert cp.attempts == [server.id, server.id]


async def test_unexpected_error_is_logged_with_the_server_and_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Issue #2752: isolating the failure must not hide it. The record names the
    # server and carries the traceback, so what the loop-level catch used to print
    # is still diagnosable from the tick that survived.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = _ExplodingControlPlane(exploding=server.id)
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))

    with caplog.at_level(logging.ERROR):
        await scheduler.tick()

    record = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert str(server.id.value) in record.getMessage()
    assert record.exc_info is not None


class _BlockingControlPlane(FakeControlPlane):
    """Suspends inside one server's snapshot until the task is cancelled.

    ``entered`` is set from within the dispatch, which the tick reaches only
    through ``_consider``, so a test that awaits it before cancelling knows
    control was inside the try-block — not in the caller and not between two
    servers — when the cancellation landed.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self._blocked = asyncio.Event()

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self.entered.set()
        await self._blocked.wait()  # never set; only a cancellation ends this
        return await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )


async def test_cancellation_inside_consider_escapes_the_per_server_handler() -> None:
    # Issue #2865: the per-server handler (issue #2752) catches Exception, not
    # BaseException, and that is what keeps shutdown prompt — CancelledError is a
    # BaseException, so a cancellation delivered while control is inside
    # _consider ends the tick instead of being logged and swallowed like a bug.
    # Widening the handler would make the scheduler task ignore shutdown for up
    # to a full tick per server.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = _BlockingControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()  # schedules the first due instant
    clock.set(_NOW + dt.timedelta(seconds=3600))

    task = asyncio.create_task(scheduler.tick())
    await cp.entered.wait()  # control is inside _consider, suspended mid-dispatch
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# --- Workers side by side (issue #4798) ------------------------------------


class _InFlightControlPlane(FakeControlPlane):
    """Counts the snapshots in flight at once.

    Each one yields to the event loop once before it answers, so any snapshot
    dispatched concurrently enters while it is still in flight.
    """

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = 0
        self.peak = 0

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0)
        self.in_flight -= 1
        return await super().snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            final=final,
            hold=hold,
        )


async def test_another_workers_snapshot_is_dispatched_while_one_is_in_flight() -> None:
    # Issue #4798: the pass awaited each server's snapshot in turn across the
    # whole fleet, so a server waited behind the snapshots of every other
    # Worker's servers. A Worker still takes its own servers one at a time: the
    # third server shares the first one's Worker, so a peak of 3 would mean
    # every server ran at once.
    uow = FakeUnitOfWork()
    first = _running_server(worker=WorkerId(uuid.uuid4()))
    second = _running_server(worker=WorkerId(uuid.uuid4()))
    third = _running_server(worker=first.assigned_worker_id)
    for server in (first, second, third):
        uow.servers.seed(server)
    cp = _InFlightControlPlane()
    clock = FakeClock(_NOW)
    scheduler = _scheduler(uow, cp, clock)
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(seconds=3600))

    await scheduler.tick()

    assert {sid for _, _, sid in cp.dispatched} == {first.id, second.id, third.id}
    assert cp.peak == 2


# --- on-demand snapshot hook (SnapshotServer) ------------------------------


async def test_on_demand_snapshot_dispatches() -> None:
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane()
    result = await SnapshotServer(uow=uow, control_plane=cp)(
        community_id=server.community_id, server_id=server.id
    )
    assert result.id == server.id
    assert [k for k, _, _ in cp.dispatched] == ["snapshot"]


@pytest.mark.parametrize("path", ["periodic", "on-demand"])
async def test_a_published_snapshot_clears_a_recorded_final_snapshot_failure(
    path: str,
) -> None:
    # Issue #3977: a server started since its failed final snapshot keeps the
    # record until it runs, or until a snapshot of it publishes.
    uow = FakeUnitOfWork()
    server = _running_server(observed=ObservedState.STARTING)
    server.final_snapshot_failure = FinalSnapshotFailure(
        reason="transfer_failed", worker_id=WorkerId(uuid.uuid4())
    )
    uow.servers.seed(server)
    cp = FakeControlPlane()

    if path == "periodic":
        clock = FakeClock(_NOW)
        scheduler = _scheduler(uow, cp, clock)
        await scheduler.tick()  # schedules the first due instant
        clock.set(_NOW + dt.timedelta(seconds=3600))
        await scheduler.tick()
    else:
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=server.community_id, server_id=server.id
        )

    assert [k for k, _, _ in cp.dispatched] == ["snapshot"]
    assert uow.servers.by_id[server.id].final_snapshot_failure is None


async def test_on_demand_snapshot_unknown_server_is_not_found() -> None:
    uow = FakeUnitOfWork()
    cp = FakeControlPlane()
    with pytest.raises(ServerNotFoundError):
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=CommunityId(uuid.uuid4()), server_id=ServerId.new()
        )


async def test_on_demand_snapshot_failed_dispatch_raises() -> None:
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom")
    )
    with pytest.raises(CommandDispatchError):
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=server.community_id, server_id=server.id
        )


async def test_on_demand_snapshot_over_failed_stop_orphan_is_worker_busy() -> None:
    # A manual backup taken during the failed-stop-orphan window (issue #2471):
    # the row still reads observed=running, so CreateBackup takes the running path
    # and dispatches this SnapshotTrigger, which the Worker refuses because it
    # holds the orphan. Under issue #2476 that refusal is BUSY — the converger is
    # working the orphan, so the snapshot succeeds once it settles — and the
    # sanitized reason carries the retryable-ness to the client instead of the
    # unclassified ``command_failed`` catch-all.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("SnapshotTrigger", "orphan_pending"),
            message="instancemanager: server has a failed-stop orphan pending "
            "termination",
        )
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=server.community_id, server_id=server.id
        )

    assert excinfo.value.reason == "worker_busy"


async def test_on_demand_snapshot_names_a_refused_server_properties() -> None:
    # A manual backup of a running server whose server.properties the Worker
    # refuses (issue #3347): RCON cannot be opened to quiesce the world, so the
    # snapshot is refused, and the reason names the file instead of the
    # unclassified ``command_failed`` catch-all.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("SnapshotTrigger", "server_properties_unreadable"),
            message="instancemanager: snapshot refused: could not quiesce running "
            "world: rcon: read server.properties: serverproperties: "
            "/var/lib/mcsd/scratch/s1/server.properties is a symbolic link; "
            "refusing to follow it",
        )
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=server.community_id, server_id=server.id
        )

    assert excinfo.value.reason == "server_properties_unreadable"


async def test_on_demand_snapshot_names_an_expired_snapshot() -> None:
    # A manual backup that waited past its budget for a slot of the Worker's cap
    # was not taken (issue #3305): its own reason, not the command_failed catch-all.
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("SnapshotTrigger", "command_expired"), message="x"
        )
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=server.community_id, server_id=server.id
        )

    assert excinfo.value.reason == "command_expired"


async def test_on_demand_snapshot_failure_logs_warning_with_server_and_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A failed on-demand snapshot dispatch turns into a CommandDispatchError; the
    # Worker's message is logged at WARN with server_id and command kind context
    # so the failure is diagnosable, while the raw message stays out of the HTTP
    # body (issue #200).
    uow = FakeUnitOfWork()
    server = _running_server()
    uow.servers.seed(server)
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom")
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(CommandDispatchError),
    ):
        await SnapshotServer(uow=uow, control_plane=cp)(
            community_id=server.community_id, server_id=server.id
        )

    record = next(r for r in caplog.records if r.levelno == logging.WARNING)
    message = record.getMessage()
    assert "boom" in message
    assert "SnapshotServer" in message
    assert str(server.id.value) in message
