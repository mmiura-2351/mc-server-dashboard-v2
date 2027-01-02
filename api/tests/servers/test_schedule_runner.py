"""Use-case tests for the general-scheduler runner.

Drives :class:`RunScheduleTick` (wrapping the real :class:`ExecuteScheduleAction`
over the lifecycle/command/backup use cases) against in-memory fakes and a faked clock,
covering the outcome taxonomy (success / skipped / failure / unknown), the
missed-run semantics (overdue backup coalesces to one catch-up; overdue non-backup
does not fire late), the bounded backup retry, the run-history cap, audit +
notification emission, and per-schedule tick isolation.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
from typing import Any, cast

import pytest

from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.audit.domain.operations import (
    SCHEDULE_RUN,
    TARGET_SCHEDULE,
)
from mc_server_dashboard_api.core.adapters.database import DatabaseConnectError
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.fleet.domain.real_time_events import EventStream
from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.adapters.notifier import RealTimeEventsNotifier
from mc_server_dashboard_api.servers.adapters.schedule_loop import (
    drain_schedule_loop,
    run_schedule_loop,
)
from mc_server_dashboard_api.servers.adapters.store_capacity import (
    UnmeasuredStoreCapacity,
    WatchedStoreCapacity,
)
from mc_server_dashboard_api.servers.application.backups import (
    CreateBackup,
    PruneScheduledBackups,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    SendServerCommand,
    StartServer,
    StopServer,
)
from mc_server_dashboard_api.servers.application.schedule_runner import (
    LATE_RUN_GRACE,
    WARNING_GRACE_FLOOR,
    ActionResult,
    Deferred,
    ExecuteScheduleAction,
    RunScheduleTick,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    SnapshotServer,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    MAX_CONSOLE_LINE_BYTES,
    CommandOutcome,
    CommandStatus,
    PinnedWorkerState,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import ServerAssignedError
from mc_server_dashboard_api.servers.domain.schedule import (
    Cadence,
    Schedule,
    ScheduleAction,
    ScheduleId,
    ScheduleRun,
    ScheduleRunOutcome,
    WarningStep,
)
from mc_server_dashboard_api.servers.domain.store_capacity import StoreCapacity
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.storage.domain.capacity import (
    CapacityProbe,
    CapacityReading,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.servers.fakes import (
    DatabaseOutageError,
    FakeBackupArchiveStore,
    FakeBackupRepository,
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeServerNotifier,
    FakeServerRepository,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
    OutageUnitOfWork,
    SessionTrackingUnitOfWork,
)

_NOW = dt.datetime(2026, 7, 11, 12, 0, 30, tzinfo=dt.timezone.utc)
_HOUR = 3600
_WORKER = WorkerId(uuid.uuid4())
# The stock reconciler.grace_seconds, which bounds a held backup's deferral.
_DEFERRAL_BOUND = dt.timedelta(seconds=660)
_TICK = dt.timedelta(seconds=20)


def _server(
    *,
    desired: DesiredState,
    observed: ObservedState,
    worker: WorkerId | None,
) -> Server:
    return Server(
        id=ServerId.new(),
        community_id=CommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=worker,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _running_server() -> Server:
    return _server(
        desired=DesiredState.RUNNING, observed=ObservedState.RUNNING, worker=_WORKER
    )


def _stopped_server() -> Server:
    return _server(
        desired=DesiredState.STOPPED, observed=ObservedState.STOPPED, worker=None
    )


def _schedule(
    server: Server,
    *,
    action: ScheduleAction,
    cadence: Cadence | None = None,
    command: str | None = None,
    warning_steps: tuple[WarningStep, ...] = (),
    only_when_running: bool | None = None,
    next_run_at: dt.datetime,
    last_run_at: dt.datetime | None = None,
    enabled: bool = True,
) -> Schedule:
    return Schedule(
        id=ScheduleId.new(),
        server_id=server.id,
        name="nightly",
        action=action,
        cadence=cadence or Cadence.from_interval(_HOUR),
        enabled=enabled,
        created_at=_NOW,
        updated_at=_NOW,
        command=command,
        warning_steps=warning_steps,
        only_when_running=only_when_running,
        next_run_at=next_run_at,
        last_run_at=last_run_at,
    )


class _SettledRunner(RunScheduleTick):
    """The runner, each tick awaited to the end of the runs it started.

    The tests that drive it tick by tick read a tick's runs once it returns. The
    schedule loop does not wait for them.
    """

    async def tick(self) -> None:
        await super().tick()
        await self.wait_for_runs()


@dataclass
class _Env:
    uow: FakeUnitOfWork
    runner: RunScheduleTick
    notifier: FakeServerNotifier
    audit: RecordingAuditRecorder
    control_plane: FakeControlPlane
    clock: FakeClock


def _env(
    *,
    control_plane: FakeControlPlane | None = None,
    backup_store: FakeBackupArchiveStore | None = None,
    clock: FakeClock | None = None,
    store_generation: FakeStoreGenerationReader | None = None,
    store_capacity: StoreCapacity | None = None,
    history_cap: int = 50,
    backup_retry_delay: dt.timedelta = dt.timedelta(minutes=30),
    warning_grace: dt.timedelta = WARNING_GRACE_FLOOR,
    deferral_bound: dt.timedelta = _DEFERRAL_BOUND,
    uow: FakeUnitOfWork | None = None,
) -> _Env:
    uow = uow or FakeUnitOfWork()
    cp = control_plane or FakeControlPlane()
    the_clock = clock or FakeClock(_NOW)
    store = backup_store or FakeBackupArchiveStore()

    def make_execute() -> ExecuteScheduleAction:
        return ExecuteScheduleAction(
            uow=uow,
            send_command=SendServerCommand(uow=uow, control_plane=cp),
            start_server=StartServer(
                uow=uow,
                control_plane=cp,
                clock=the_clock,
                jar_provisioner=FakeJarProvisioner(),
                store_generation=store_generation or FakeStoreGenerationReader(),
                # An accepted EULA, so a scheduled start reaches its dispatch.
                file_store=FakeFileStore(seed_eula=True),
            ),
            stop_server=StopServer(
                store_generation=FakeStoreGenerationReader(),
                uow=uow,
                control_plane=cp,
                clock=the_clock,
            ),
            restart_server=RestartServer(
                uow=uow,
                control_plane=cp,
                clock=the_clock,
                store_generation=FakeStoreGenerationReader(),
            ),
            create_backup=CreateBackup(
                uow=uow,
                backup_store=store,
                snapshot_server=SnapshotServer(uow=uow, control_plane=cp),
                clock=the_clock,
                store_capacity=store_capacity or UnmeasuredStoreCapacity(),
            ),
        )

    notifier = FakeServerNotifier()
    audit = RecordingAuditRecorder()
    runner = _SettledRunner(
        uow=uow,
        make_execute=make_execute,
        send_command=SendServerCommand(uow=uow, control_plane=cp),
        warning_uow=uow,
        calculator=CronsimNextRunCalculator(),
        audit=audit,
        notifier=notifier,
        clock=the_clock,
        deferral_bound=deferral_bound,
        history_cap=history_cap,
        backup_retry_delay=backup_retry_delay,
        warning_grace=warning_grace,
        # Fires after any successful backup action, isolated so its failure never
        # fails the run. One per prune, each with a unit of work of its own over the
        # same rows, as in the app.
        make_prune=lambda: PruneScheduledBackups(
            uow=FakeUnitOfWork(servers=uow.servers, backups=uow.backups),
            backup_store=store,
            audit=audit,
        ),
    )
    return _Env(uow, runner, notifier, audit, cp, the_clock)


def _runs(env: _Env, schedule: Schedule) -> list[ScheduleRunOutcome]:
    return [
        run.outcome
        for run in env.uow.schedule_runs.rows
        if run.schedule_id == schedule.id
    ]


async def test_due_schedule_executes_once_records_success_and_advances() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert [k for k, *_ in env.control_plane.dispatched] == ["command"]
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert env.notifier.notifications == []
    assert len(env.audit.events) == 1
    event = env.audit.events[0]
    assert event.operation == SCHEDULE_RUN
    assert event.outcome is Outcome.SUCCESS
    assert event.actor_id is None
    assert event.target_type == TARGET_SCHEDULE
    assert event.target_id == schedule.id.value
    assert event.community_id == server.community_id.value
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.last_run_at == _NOW
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


async def test_cron_schedule_advances_via_calculator() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        cadence=Cadence.from_cron("0 * * * *"),  # top of every hour
        command="say hi",
        next_run_at=_NOW.replace(minute=0, second=0),  # the 12:00 occurrence
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == _NOW.replace(hour=13, minute=0, second=0)


async def test_command_on_stopped_server_records_skipped_no_notification() -> None:
    env = _env()
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    assert env.notifier.notifications == []
    assert env.audit.events == []
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.last_run_at == _NOW
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


async def test_start_when_already_running_is_skipped() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    assert env.notifier.notifications == []


@pytest.mark.parametrize(
    "observed",
    [ObservedState.STARTING, ObservedState.STOPPING, ObservedState.UNKNOWN],
)
async def test_backup_on_transitional_server_is_skipped(
    observed: ObservedState,
) -> None:
    # ``stopping`` and ``unknown`` under a running intent are shapes a row takes after a
    # failed stop, while the Worker settles the orphan. A scheduled backup records a
    # SKIP each run rather than dispatch into the Worker's refusal and bank a failure,
    # and a skip fires no notification.
    env = _env()
    server = _server(desired=DesiredState.RUNNING, observed=observed, worker=_WORKER)
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    assert env.notifier.notifications == []
    assert await env.uow.backups.list_for_server(server.id) == []


async def test_only_when_running_backup_on_stopped_server_is_skipped() -> None:
    # With the option on (the default), an occurrence that finds the server stopped
    # records a SKIP (no archive, no notification) and next_run_at advances normally.
    env = _env()
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    assert _run_details(env, schedule) == ["server not running"]
    assert await env.uow.backups.list_for_server(server.id) == []
    assert env.notifier.notifications == []
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


async def test_only_when_running_backup_on_running_server_succeeds() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert len(await env.uow.backups.list_for_server(server.id)) == 1


async def test_backup_with_option_off_still_backs_up_a_stopped_server() -> None:
    env = _env()
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert len(await env.uow.backups.list_for_server(server.id)) == 1


# The store generation moves only when a publish or an at-rest write changes the
# store. A stopped server at the generation of its previous scheduled backup
# would be archived to the same bytes again, every run, until the disk fills.


def _interval_backup_of_a_stopped_server(env: _Env) -> Schedule:
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    return schedule


async def _run_occurrences(env: _Env, schedule: Schedule, count: int) -> None:
    for _ in range(count):
        due = env.uow.schedules.by_id[schedule.id].next_run_at
        assert due is not None
        await _tick_at(env, due)


async def test_an_unchanged_stopped_server_is_archived_once_then_skipped() -> None:
    store = FakeBackupArchiveStore()
    env = _env(backup_store=store)
    schedule = _interval_backup_of_a_stopped_server(env)

    await _run_occurrences(env, schedule, 4)

    assert _rows(env, schedule) == [
        (ScheduleRunOutcome.SUCCESS, None),
        (ScheduleRunOutcome.SKIPPED, "unchanged"),
        (ScheduleRunOutcome.SKIPPED, "unchanged"),
        (ScheduleRunOutcome.SKIPPED, "unchanged"),
    ]
    assert _archive_attempts(store) == 1
    assert len(await env.uow.backups.list_for_server(schedule.server_id)) == 1


async def test_a_publish_between_two_runs_archives_again() -> None:
    store = FakeBackupArchiveStore()
    env = _env(backup_store=store)
    schedule = _interval_backup_of_a_stopped_server(env)

    await _run_occurrences(env, schedule, 2)
    store.generation += 1
    await _run_occurrences(env, schedule, 2)

    assert _rows(env, schedule) == [
        (ScheduleRunOutcome.SUCCESS, None),
        (ScheduleRunOutcome.SKIPPED, "unchanged"),
        (ScheduleRunOutcome.SUCCESS, None),
        (ScheduleRunOutcome.SKIPPED, "unchanged"),
    ]
    assert _archive_attempts(store) == 2


# Below 10% free a scheduled backup writes nothing, so the store keeps headroom
# for snapshots and compaction. Manual backups still run. The reading goes
# through the real watch, so the threshold is the one the API applies.


class _Probe(CapacityProbe):
    """Reads ``free_bytes`` of a 1000-byte filesystem."""

    def __init__(self, free_bytes: int) -> None:
        self.free_bytes = free_bytes

    @property
    def name(self) -> str:
        return "fake"

    async def read(self) -> CapacityReading:
        return CapacityReading(total_bytes=1000, free_bytes=self.free_bytes)


async def _read(capacity: WatchedStoreCapacity, probe: _Probe, free_bytes: int) -> None:
    probe.free_bytes = free_bytes
    await capacity.probe_once()


async def _store_at(free_bytes: int) -> tuple[WatchedStoreCapacity, _Probe]:
    probe = _Probe(free_bytes)
    capacity = WatchedStoreCapacity(probe, clock=FakeClock(_NOW))
    await capacity.probe_once()
    return capacity, probe


async def test_below_ten_percent_a_scheduled_backup_skips_and_a_manual_one_runs() -> (
    None
):
    store = FakeBackupArchiveStore()
    capacity, _ = await _store_at(99)
    env = _env(backup_store=store, store_capacity=capacity)
    schedule = _interval_backup_of_a_stopped_server(env)

    await env.runner.tick()

    assert _rows(env, schedule) == [(ScheduleRunOutcome.SKIPPED, "storage low")]
    assert _archive_attempts(store) == 0
    assert await env.uow.backups.list_for_server(schedule.server_id) == []

    server = env.uow.servers.by_id[schedule.server_id]
    manual = await CreateBackup(
        uow=env.uow,
        backup_store=store,
        snapshot_server=SnapshotServer(uow=env.uow, control_plane=env.control_plane),
        clock=env.clock,
        store_capacity=capacity,
    )(
        community_id=server.community_id,
        server_id=server.id,
        source=BackupSource.MANUAL,
    )
    assert manual.source is BackupSource.MANUAL
    assert _archive_attempts(store) == 1


async def test_an_unchanged_server_below_ten_percent_is_skipped_unchanged() -> None:
    capacity, probe = await _store_at(500)
    env = _env(store_capacity=capacity)
    schedule = _interval_backup_of_a_stopped_server(env)
    await _run_occurrences(env, schedule, 1)

    await _read(capacity, probe, 99)
    await _run_occurrences(env, schedule, 1)

    assert _rows(env, schedule) == [
        (ScheduleRunOutcome.SUCCESS, None),
        (ScheduleRunOutcome.SKIPPED, "unchanged"),
    ]


async def test_storage_low_notifies_once_per_schedule_until_another_outcome() -> None:
    capacity, probe = await _store_at(99)
    env = _env(store_capacity=capacity)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _run_occurrences(env, schedule, 2)
    await _read(capacity, probe, 500)
    await _run_occurrences(env, schedule, 1)
    await _read(capacity, probe, 99)
    await _run_occurrences(env, schedule, 1)

    assert _rows(env, schedule) == [
        (ScheduleRunOutcome.SKIPPED, "storage low"),
        (ScheduleRunOutcome.SKIPPED, "storage low"),
        (ScheduleRunOutcome.SUCCESS, None),
        (ScheduleRunOutcome.SKIPPED, "storage low"),
    ]
    skipped = (
        server.id,
        "schedule_skipped",
        ScheduleAction.BACKUP,
        None,
        "storage low",
    )
    assert env.notifier.notifications == [skipped, skipped]


# A stop holds its Worker until the final snapshot settles. An archive taken then
# would lack that snapshot, so CreateBackup refuses the row ``server_assigned``.
# The occurrence is not a skip and not a failure: it is not recorded, its
# ``next_run_at`` stays, and the next tick runs it again.


def _deferred_lines(caplog: pytest.LogCaptureFixture, schedule: Schedule) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
        and str(schedule.id.value) in record.getMessage()
        and "deferred" in record.getMessage()
    ]


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN]
)
async def test_a_backup_of_a_server_a_worker_still_holds_waits_for_the_next_tick(
    observed: ObservedState, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    env = _env()
    server = _server(desired=DesiredState.STOPPED, observed=observed, worker=_WORKER)
    due = _NOW - dt.timedelta(seconds=10)
    schedule = _schedule(
        server, action=ScheduleAction.BACKUP, only_when_running=False, next_run_at=due
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == []
    assert env.uow.schedules.by_id[schedule.id].next_run_at == due
    assert await env.uow.backups.list_for_server(server.id) == []
    assert env.notifier.notifications == []
    assert env.audit.events == []
    assert len(_deferred_lines(caplog, schedule)) == 1

    # The final snapshot settles and the stop releases the server: the next tick
    # takes the backup.
    env.uow.servers.by_id[server.id].assigned_worker_id = None
    env.clock.set(_NOW + dt.timedelta(seconds=20))
    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert len(await env.uow.backups.list_for_server(server.id)) == 1


@dataclass(frozen=True)
class _StopLandsFirst(CreateBackup):
    """Lands a stop between the runner's read of the row and the backup's own.

    The runner reads the row outside the lifecycle lock, so a stop can make the
    running server it saw read at rest, still assigned, by the time the backup
    reads it.
    """

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        source: BackupSource,
        created_by: uuid.UUID | None = None,
    ) -> Backup:
        assert isinstance(self.uow, FakeUnitOfWork)
        stored = self.uow.servers.by_id[server_id]
        stored.desired_state = DesiredState.STOPPED
        stored.observed_state = ObservedState.STOPPED
        return await super().__call__(
            community_id=community_id,
            server_id=server_id,
            source=source,
            created_by=created_by,
        )


async def test_a_backup_raced_by_a_stop_waits_for_the_next_tick(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    env = _env()
    server = _running_server()
    due = _NOW - dt.timedelta(seconds=10)
    schedule = _schedule(
        server, action=ScheduleAction.BACKUP, only_when_running=False, next_run_at=due
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    base_factory = env.runner.make_execute

    def _make_raced() -> ExecuteScheduleAction:
        base = base_factory()
        return replace(
            base,
            create_backup=_StopLandsFirst(
                **{
                    f.name: getattr(base.create_backup, f.name)
                    for f in fields(base.create_backup)
                }
            ),
        )

    env.runner.make_execute = _make_raced

    await env.runner.tick()

    assert _runs(env, schedule) == []
    assert env.uow.schedules.by_id[schedule.id].next_run_at == due
    assert await env.uow.backups.list_for_server(server.id) == []
    assert env.notifier.notifications == []
    assert env.runner._backup_retry == {}
    assert len(_deferred_lines(caplog, schedule)) == 1


@dataclass(frozen=True)
class _RefusesAssigned(StartServer):
    """A start that answers ``server_assigned``, which only a backup defers."""

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        accept_eula: bool = False,
        actor_id: uuid.UUID | None = None,
    ) -> Server:
        raise ServerAssignedError(str(server_id.value))


async def test_only_a_backup_is_deferred_on_server_assigned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Any other action refused ``server_assigned`` is an ordinary failure: it is
    # recorded and advances rather than being owed at every tick.
    caplog.set_level(logging.INFO)
    env = _env()
    server = _stopped_server()
    schedule = _schedule(
        server, action=ScheduleAction.START, next_run_at=_NOW - dt.timedelta(seconds=10)
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    base_factory = env.runner.make_execute

    def _make_refusing() -> ExecuteScheduleAction:
        base = base_factory()
        return replace(
            base,
            start_server=_RefusesAssigned(
                **{
                    f.name: getattr(base.start_server, f.name)
                    for f in fields(base.start_server)
                }
            ),
        )

    env.runner.make_execute = _make_refusing

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW
    assert _deferred_lines(caplog, schedule) == []


async def test_a_backup_retry_of_a_server_a_worker_still_holds_waits_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # fails -> arms the retry
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    # At the retry, the server is at rest but a stop still holds its Worker.
    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    store._missing = False
    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert len(_deferred_lines(caplog, schedule)) == 1

    # Released: the next tick takes the retry it still owes.
    env.uow.servers.by_id[server.id].assigned_worker_id = None
    env.clock.set(_NOW + dt.timedelta(minutes=30, seconds=20))
    await env.runner.tick()

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
    ]
    assert env.runner._deferred == {}


def _started_at_now(env: _Env, *, seen_running: bool = False) -> None:
    """The API started at ``_NOW``: the startup reset ran then."""

    base_factory = env.runner.make_execute
    env.runner.make_execute = lambda: replace(
        base_factory(),
        startup_reset_at=lambda: _NOW,
        seen_running=lambda _server_id: seen_running,
    )


@pytest.mark.parametrize("action", [ScheduleAction.BACKUP, ScheduleAction.COMMAND])
@pytest.mark.parametrize(
    "reports",
    [
        [],
        [ObservedState.STOPPED],
        [ObservedState.STOPPED, ObservedState.STARTING],
    ],
    ids=["api-restarted", "worker-restarted", "worker-restarted-and-boots"],
)
async def test_an_action_waits_for_a_server_that_has_not_run_since_the_api_started(
    action: ScheduleAction, reports: list[ObservedState]
) -> None:
    # The Worker is back 25 s after the API, past the runner's first tick. One that
    # restarted too first reports the server stopped, and the reconciler starts it.
    env = _env()
    _started_at_now(env)
    server = _server(
        desired=DesiredState.RUNNING, observed=ObservedState.UNKNOWN, worker=_WORKER
    )
    server.observed_at = _NOW
    due = _NOW - dt.timedelta(seconds=10)
    schedule = _schedule(
        server,
        action=action,
        command="say hi" if action is ScheduleAction.COMMAND else None,
        next_run_at=due,
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    at = _NOW + dt.timedelta(seconds=20)
    env.clock.set(at)
    await env.runner.tick()
    for observed in [*reports, ObservedState.RUNNING]:
        assert _runs(env, schedule) == []
        assert env.uow.schedules.by_id[schedule.id].next_run_at == due
        at += dt.timedelta(seconds=20)
        env.uow.servers.by_id[server.id].observe(observed, at)
        env.clock.set(at)
        await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert env.runner._deferred == {}


async def test_a_server_that_ran_since_the_api_started_is_not_waited_for() -> None:
    env = _env()
    _started_at_now(env, seen_running=True)
    server = _server(
        desired=DesiredState.RUNNING, observed=ObservedState.CRASHED, worker=_WORKER
    )
    schedule = _schedule(server, action=ScheduleAction.BACKUP, next_run_at=_NOW)
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    env.clock.set(_NOW + dt.timedelta(seconds=20))

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]


async def test_a_server_its_worker_reports_unknown_is_not_waited_for() -> None:
    env = _env()
    _started_at_now(env)
    server = _server(
        desired=DesiredState.RUNNING, observed=ObservedState.UNKNOWN, worker=_WORKER
    )
    server.observed_at = _NOW + dt.timedelta(seconds=5)
    schedule = _schedule(server, action=ScheduleAction.BACKUP, next_run_at=_NOW)
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    env.clock.set(_NOW + dt.timedelta(seconds=20))

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]


# The row can stay held for as long as the Worker refuses the snapshot. So the
# deferral is bounded: logged once when it begins, and past the
# bound the backup is recorded as skipped ``server_assigned``. Hourly cron
# cadences keep the next occurrence clear of the ticks below.
_HOURLY = Cadence.from_cron("0 * * * *")


def _rows(env: _Env, schedule: Schedule) -> list[tuple[ScheduleRunOutcome, str | None]]:
    return [
        (run.outcome, run.detail)
        for run in env.uow.schedule_runs.rows
        if run.schedule_id == schedule.id
    ]


def _gave_up_lines(caplog: pytest.LogCaptureFixture, schedule: Schedule) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and str(schedule.id.value) in record.getMessage()
        and "recorded as skipped" in record.getMessage()
    ]


async def _tick_at(env: _Env, at: dt.datetime) -> None:
    env.clock.set(at)
    await env.runner.tick()


def _held_server() -> Server:
    return _server(
        desired=DesiredState.STOPPED, observed=ObservedState.STOPPED, worker=_WORKER
    )


async def test_a_held_backup_is_deferred_up_to_the_bound_then_skipped_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    env = _env()
    server = _held_server()
    due = _NOW.replace(minute=0, second=0)
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=due,
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    # Deferred at every tick up to the bound itself, and logged once.
    elapsed = dt.timedelta(0)
    while elapsed <= _DEFERRAL_BOUND:
        await _tick_at(env, _NOW + elapsed)
        elapsed += _TICK
    assert _rows(env, schedule) == []
    assert env.uow.schedules.by_id[schedule.id].next_run_at == due
    assert len(_deferred_lines(caplog, schedule)) == 1
    assert _gave_up_lines(caplog, schedule) == []

    # Past it: one skipped run, and the schedule moves on to its next occurrence.
    await _tick_at(env, _NOW + elapsed)
    assert _rows(env, schedule) == [(ScheduleRunOutcome.SKIPPED, "server_assigned")]
    assert len(_gave_up_lines(caplog, schedule)) == 1
    assert env.runner._deferred == {}
    next_run = due + dt.timedelta(hours=1)
    assert env.uow.schedules.by_id[schedule.id].next_run_at == next_run
    assert await env.uow.backups.list_for_server(server.id) == []
    assert env.notifier.notifications == []

    # That occurrence, still held, gets a whole bound of its own.
    await _tick_at(env, next_run)
    assert len(_rows(env, schedule)) == 1
    assert len(_deferred_lines(caplog, schedule)) == 2

    # Released: it is backed up.
    env.uow.servers.by_id[server.id].assigned_worker_id = None
    await _tick_at(env, next_run + _TICK)
    assert _rows(env, schedule)[1:] == [(ScheduleRunOutcome.SUCCESS, None)]


async def test_a_hold_after_a_released_one_gets_a_whole_bound() -> None:
    env = _env()
    server = _held_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await _tick_at(env, _NOW)  # deferred
    env.uow.servers.by_id[server.id].assigned_worker_id = None
    await _tick_at(env, _NOW + _TICK)
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert env.runner._deferred == {}

    # The next occurrence is due more than a bound after the first deferral, and
    # a stop holds the row again: the deferral is timed from now, not from then.
    next_run = env.uow.schedules.by_id[schedule.id].next_run_at
    assert next_run is not None and next_run - _NOW > _DEFERRAL_BOUND
    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    await _tick_at(env, next_run)

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert env.uow.schedules.by_id[schedule.id].next_run_at == next_run


async def test_a_held_occurrence_an_edit_moves_on_gets_a_whole_bound() -> None:
    env = _env()
    server = _held_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await _tick_at(env, _NOW)  # deferred

    # An edit moves the occurrence on while a stop still holds the row: the new
    # one, due more than a bound after the first deferral, is deferred afresh.
    later = _NOW + 2 * _DEFERRAL_BOUND
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], later
    )
    await _tick_at(env, later)

    assert _rows(env, schedule) == []
    assert env.uow.schedules.by_id[schedule.id].next_run_at == later


async def test_a_held_retry_is_bounded_too_and_leaves_next_run_at(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    bound = dt.timedelta(seconds=60)
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store, deferral_bound=bound)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # fails -> arms the retry 30 minutes on
    # Far enough out that an advance would show.
    next_run = _NOW + dt.timedelta(days=1)
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], next_run
    )

    # At the retry a stop holds the row, for longer than the bound.
    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    store._missing = False
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)
    await _tick_at(env, retry_at + bound)
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    await _tick_at(env, retry_at + bound + _TICK)

    # The retry is spent as one skipped run, and never moves next_run_at.
    assert _rows(env, schedule)[1:] == [(ScheduleRunOutcome.SKIPPED, "server_assigned")]
    assert env.uow.schedules.by_id[schedule.id].next_run_at == next_run
    assert env.runner._backup_retry == {}
    assert len(_deferred_lines(caplog, schedule)) == 1


async def test_a_held_occurrence_with_a_retry_pending_is_skipped_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # fails -> arms the retry 30 minutes on

    # An occurrence comes due with the retry, on a row a stop now holds, and the
    # hold outlasts two bounds.
    retry_at = _NOW + dt.timedelta(minutes=30)
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], retry_at
    )
    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    store._missing = False
    elapsed = dt.timedelta(0)
    while elapsed <= 2 * _DEFERRAL_BOUND + _TICK:
        await _tick_at(env, retry_at + elapsed)
        elapsed += _TICK

    # One skipped run stands for the backup the schedule owes. The retry would
    # meet the same hold, so it goes with the occurrence rather than being
    # deferred and skipped a second time.
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SKIPPED,
    ]
    assert env.runner._backup_retry == {}
    assert len(_deferred_lines(caplog, schedule)) == 1


async def test_a_held_occurrence_skip_keeps_a_retry_not_yet_due() -> None:
    # 03:00 fails and arms the retry for 03:30. 03:10 is held past the bound and
    # skipped at about 03:21, and the hold ends at 03:25: the retry the 03:00
    # failure is owed still runs, though the next occurrence is a day away.
    day = dt.datetime(2026, 7, 11, tzinfo=dt.timezone.utc)
    store = FakeBackupArchiveStore(missing=True)  # the 03:00 occurrence fails
    env = _env(backup_store=store, clock=FakeClock(day.replace(hour=3)))
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=Cadence.from_cron("0,10 3 * * *"),
        only_when_running=False,
        next_run_at=day.replace(hour=3),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()
    assert env.runner._backup_retry == {
        schedule.id: (day.replace(hour=3, minute=30), None)
    }

    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    store._missing = False
    held_at = day.replace(hour=3, minute=10)
    await _tick_at(env, held_at)
    await _tick_at(env, held_at + _DEFERRAL_BOUND + _TICK)
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SKIPPED,
    ]
    assert env.runner._backup_retry == {
        schedule.id: (day.replace(hour=3, minute=30), None)
    }

    env.uow.servers.by_id[server.id].assigned_worker_id = None  # released at 03:25
    await _tick_at(env, day.replace(hour=3, minute=30))

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SKIPPED,
        ScheduleRunOutcome.SUCCESS,
    ]
    assert env.runner._backup_retry == {}
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == day.replace(day=12, hour=3)


async def test_a_held_occurrence_skip_takes_a_retry_due_that_very_tick() -> None:
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # fails -> arms the retry 30 minutes on
    retry_at = _NOW + dt.timedelta(minutes=30)
    assert env.runner._backup_retry == {schedule.id: (retry_at, None)}

    # An occurrence first deferred a bound and a tick before the retry is skipped
    # at the retry's own instant. The retry is due then, so it goes with it.
    first = retry_at - _DEFERRAL_BOUND - _TICK
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], first
    )
    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    store._missing = False
    at = first
    while at <= retry_at:
        await _tick_at(env, at)
        at += _TICK

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SKIPPED,
    ]
    assert env.runner._backup_retry == {}


def _fail_one_record(env: _Env) -> None:
    real_add = env.uow.schedule_runs.add
    failures = [RuntimeError("database down")]

    async def failing_add(run: ScheduleRun) -> None:
        if failures:
            raise failures.pop()
        await real_add(run)

    env.uow.schedule_runs.add = failing_add  # type: ignore[method-assign]


async def test_a_held_retry_whose_skip_fails_to_record_is_recorded_next_tick(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    bound = dt.timedelta(seconds=60)
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store, deferral_bound=bound)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # fails -> arms the retry 30 minutes on
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )
    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    store._missing = False
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)  # deferred

    # The retry's skipped run fails to record once: the retry stays armed, and
    # the next tick records it without opening a second window.
    _fail_one_record(env)
    past = retry_at + bound + _TICK
    await _tick_at(env, past)
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    await _tick_at(env, past + _TICK)

    assert _rows(env, schedule)[1:] == [(ScheduleRunOutcome.SKIPPED, "server_assigned")]
    assert len(_deferred_lines(caplog, schedule)) == 1
    assert len(_gave_up_lines(caplog, schedule)) == 1
    assert env.runner._backup_retry == {}
    assert env.runner._deferred == {}


async def test_a_held_backup_given_up_as_its_schedule_goes_is_not_said_recorded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    env = _env()
    server = _held_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await _tick_at(env, _NOW)  # deferred

    # Past the bound, the schedule is deleted after its claim and before the
    # skipped run's record.
    real_lock = env.uow.schedules.lock

    async def lock_then_delete(schedule_id: ScheduleId) -> Schedule | None:
        found = await real_lock(schedule_id)
        env.uow.schedules.by_id.pop(schedule_id, None)
        return found

    env.uow.schedules.lock = lock_then_delete  # type: ignore[method-assign]
    await _tick_at(env, _NOW + _DEFERRAL_BOUND + _TICK)

    assert _rows(env, schedule) == []
    assert _gave_up_lines(caplog, schedule) == []
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and str(schedule.id.value) in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "the schedule was deleted" in warnings[0]
    assert env.runner._deferred == {}


async def test_a_held_retry_given_up_as_its_schedule_goes_is_not_said_recorded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # fails -> arms the retry 30 minutes on
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )
    env.uow.servers.by_id[server.id].assigned_worker_id = _WORKER
    store._missing = False
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)  # deferred

    # Past the bound, the schedule is deleted after the retry's claim and before
    # its skipped run's record.
    real_lock = env.uow.schedules.lock

    async def lock_then_delete(schedule_id: ScheduleId) -> Schedule | None:
        found = await real_lock(schedule_id)
        env.uow.schedules.by_id.pop(schedule_id, None)
        return found

    env.uow.schedules.lock = lock_then_delete  # type: ignore[method-assign]
    await _tick_at(env, retry_at + _DEFERRAL_BOUND + _TICK)

    assert _rows(env, schedule) == [(ScheduleRunOutcome.FAILURE, "action failed")]
    assert _gave_up_lines(caplog, schedule) == []
    warnings = [
        line
        for line in _lines_naming(caplog, logging.WARNING, schedule)
        if "backup retry" in line
    ]
    assert len(warnings) == 1
    assert "the schedule was deleted" in warnings[0]
    assert env.runner._backup_retry == {}
    assert env.runner._deferred == {}


async def test_a_deferral_outlives_neither_its_schedule_nor_a_failed_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    env = _env()
    server = _held_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await _tick_at(env, _NOW)  # deferred

    # The skipped run's record fails once: the deferral stands, still past the
    # bound, and the next tick records it without opening a second window.
    _fail_one_record(env)
    past = _NOW + _DEFERRAL_BOUND + _TICK
    await _tick_at(env, past)
    assert _rows(env, schedule) == []
    await _tick_at(env, past + _TICK)
    assert _rows(env, schedule) == [(ScheduleRunOutcome.SKIPPED, "server_assigned")]
    assert len(_deferred_lines(caplog, schedule)) == 1
    assert len(_gave_up_lines(caplog, schedule)) == 1

    # A schedule deleted between ticks while deferred is swept from the record.
    other = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=past,
    )
    env.uow.schedules.seed(other)
    await _tick_at(env, past + 2 * _TICK)
    assert other.id in env.runner._deferred
    del env.uow.schedules.by_id[other.id]
    await _tick_at(env, past + 3 * _TICK)
    assert env.runner._deferred == {}


async def test_dispatch_failure_records_failure_notifies_and_advances() -> None:
    refuse = FakeControlPlane(
        outcomes={"command": CommandOutcome(status=CommandStatus.INTERNAL)}
    )
    env = _env(control_plane=refuse)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    # One notification, scoped to the server.
    assert len(env.notifier.notifications) == 1
    server_id, kind, action, outcome, _detail = env.notifier.notifications[0]
    assert server_id == server.id
    assert kind == "schedule_failed"
    assert (action, outcome) == (ScheduleAction.COMMAND, ScheduleRunOutcome.FAILURE)
    # next-run still advances (no tick-level retry).
    assert [e.outcome for e in env.audit.events] == [Outcome.ERROR]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


async def test_sustained_failures_notify_once_then_recover() -> None:
    # A schedule failing every occurrence emits one failure toast for the whole
    # incident, then one recovery toast when it clears. The run rows are recorded every
    # time.
    refuse = FakeControlPlane(
        outcomes={"command": CommandOutcome(status=CommandStatus.INTERNAL)}
    )
    env = _env(control_plane=refuse)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(60),
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # occurrence 1: fails
    env.clock.set(_NOW + dt.timedelta(minutes=1))
    await env.runner.tick()  # occurrence 2: fails again

    # Both occurrences recorded, but only the first notifies.
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]
    assert len(env.notifier.notifications) == 1

    refuse._outcomes["command"] = CommandOutcome(status=CommandStatus.OK)
    env.clock.set(_NOW + dt.timedelta(minutes=2))
    await env.runner.tick()  # recovers

    assert len(env.notifier.notifications) == 2
    server_id, kind, action, outcome, _detail = env.notifier.notifications[1]
    assert server_id == server.id
    assert kind == "schedule_recovered"
    assert (action, outcome) == (ScheduleAction.COMMAND, None)


class _DiskFullBackupStore(FakeBackupArchiveStore):
    """Raises a non-ServerError mid-archive (the disk-full case)."""

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        raise OSError("disk full")


@dataclass(frozen=True)
class _SpyPrune(PruneScheduledBackups):
    """Records invocations without pruning, so a test can assert (non-)calls."""

    calls: list[tuple[CommunityId, ServerId]] = field(default_factory=list)

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[Backup]:
        self.calls.append((community_id, server_id))
        return []


async def test_unexpected_exception_is_classified_as_failure() -> None:
    env = _env(backup_store=_DiskFullBackupStore())
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    # A non-ServerError still lands in the taxonomy, and next_run advances, so it does
    # not run again every tick.
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert [e.outcome for e in env.audit.events] == [Outcome.ERROR]
    assert len(env.notifier.notifications) == 1
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


def _run_details(env: _Env, schedule: Schedule) -> list[str | None]:
    return [
        run.detail
        for run in env.uow.schedule_runs.rows
        if run.schedule_id == schedule.id
    ]


class _StorageTimeoutBackupStore(FakeBackupArchiveStore):
    """Raises a botocore read timeout mid-archive (the storage-timeout case)."""

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        from botocore.exceptions import ReadTimeoutError

        raise ReadTimeoutError(endpoint_url="http://seaweedfs:8333/bucket/key")


class _StorageInternalErrorBackupStore(FakeBackupArchiveStore):
    """Raises a botocore ClientError 500 mid-archive (SeaweedFS with a full disk)."""

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        from botocore.exceptions import ClientError

        raise ClientError(
            {"Error": {"Code": "InternalError", "Message": "s3://bucket/secret-key"}},
            "UploadPart",
        )


class _CorruptBackupStore(FakeBackupArchiveStore):
    """Raises BackupCorruptError mid-archive (the corrupt-working-set refusal)."""

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        from mc_server_dashboard_api.servers.domain.errors import BackupCorruptError

        raise BackupCorruptError(str(server_id.value), corrupt_count=2)


class _TooLargeBackupStore(FakeBackupArchiveStore):
    """Raises BackupTooLargeError at create (a working set too large to archive)."""

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        from mc_server_dashboard_api.servers.domain.errors import BackupTooLargeError

        raise BackupTooLargeError(str(server_id.value))


class _StorageUnavailableBackupStore(FakeBackupArchiveStore):
    """Raises BackupStorageUnavailableError mid-archive (the storage-outage case)."""

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        from mc_server_dashboard_api.servers.domain.errors import (
            BackupStorageUnavailableError,
        )

        raise BackupStorageUnavailableError(str(server_id.value))


class _FailsAndTakesTheDatabaseDown(FakeBackupArchiveStore):
    """The store refuses every archive, and the database goes down with it."""

    def __init__(self, uow: OutageUnitOfWork) -> None:
        super().__init__()
        self._uow = uow
        self.attempts = 0

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        from mc_server_dashboard_api.servers.domain.errors import (
            BackupStorageUnavailableError,
        )

        self.attempts += 1
        self._uow.down = True
        raise BackupStorageUnavailableError(str(server_id.value))


async def test_backups_failing_in_a_database_outage_leave_no_rows() -> None:
    # The store refuses every archive and the database goes down with it, so no run can
    # be recorded. The occurrence must neither run again every tick nor leave a row with
    # no archive behind.
    uow = OutageUnitOfWork()
    store = _FailsAndTakesTheDatabaseDown(uow)
    env = _env(backup_store=store, uow=uow)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        # Keeps the next occurrence clear of the ticks below.
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    for tick in range(3):
        uow.down = False
        # The tick's own warnings poll meets the same outage.
        with contextlib.suppress(DatabaseOutageError):
            await _tick_at(env, _NOW + tick * _TICK)

    # It ran once: a later tick records the run it owes.
    assert store.attempts == 1
    assert env.uow.backups.by_id == {}


# A backup has no staleness cut-off, so an occurrence whose record and advance keep
# failing would run again every tick, a new archive each time. It runs once, and each
# later tick retries only its record, with the outcome and times of the run that took
# place.


class _RecordsFail:
    """Makes every run record raise while ``down`` is set, as a database outage, or
    only the records of schedule ``of``."""

    def __init__(self, env: _Env, of: Schedule | None = None) -> None:
        self.down = True
        real_add = env.uow.schedule_runs.add

        async def add(run: ScheduleRun) -> None:
            if self.down and (of is None or run.schedule_id == of.id):
                raise RuntimeError("database down")
            await real_add(run)

        env.uow.schedule_runs.add = add  # type: ignore[method-assign]


def _archive_attempts(store: FakeBackupArchiveStore) -> int:
    return sum(1 for _server_id, op in store.events if op == "create-archive")


def _run_rows(
    env: _Env, schedule: Schedule
) -> list[tuple[ScheduleRunOutcome, str | None, dt.datetime, dt.datetime]]:
    return [
        (run.outcome, run.detail, run.started_at, run.finished_at)
        for run in env.uow.schedule_runs.rows
        if run.schedule_id == schedule.id
    ]


def _lines_naming(
    caplog: pytest.LogCaptureFixture, level: int, schedule: Schedule
) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == level and str(schedule.id.value) in record.getMessage()
    ]


def _restart(env: _Env) -> None:
    """Replace the runner as an API restart does: the same wiring, no memory."""

    env.runner = _SettledRunner(
        **{
            f.name: getattr(env.runner, f.name)
            for f in fields(env.runner)
            if f.init and not f.name.startswith("_")
        }
    )


def _backup_schedule(env: _Env) -> Schedule:
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    return schedule


async def test_an_occurrence_whose_record_fails_runs_once_until_it_is_recorded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    store = FakeBackupArchiveStore()
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    outage = _RecordsFail(env)

    for tick in range(5):
        await _tick_at(env, _NOW + tick * _TICK)
    assert _archive_attempts(store) == 1
    assert _run_rows(env, schedule) == []

    outage.down = False
    await _tick_at(env, _NOW + 5 * _TICK)

    assert _archive_attempts(store) == 1
    assert _run_rows(env, schedule) == [(ScheduleRunOutcome.SUCCESS, None, _NOW, _NOW)]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == _NOW.replace(hour=13, minute=0, second=0)
    assert stored.last_run_at == _NOW
    assert _lines_naming(caplog, logging.WARNING, schedule) == [
        f"schedule {schedule.id.value}: the success run of its backup could not "
        "be recorded; the record is retried each tick, and the backup is not run "
        "again"
    ]
    assert [
        line for line in _lines_naming(caplog, logging.INFO, schedule) if "owed" in line
    ] == [
        f"schedule {schedule.id.value}: the owed success run of its backup is "
        "recorded, 0:01:40 after it ran"
    ]


async def test_a_failed_occurrence_whose_record_fails_records_one_failure() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    outage = _RecordsFail(env)

    for tick in range(5):
        await _tick_at(env, _NOW + tick * _TICK)
    outage.down = False
    await _tick_at(env, _NOW + 5 * _TICK)

    assert _archive_attempts(store) == 1
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.FAILURE, "action failed", _NOW, _NOW)
    ]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == _NOW.replace(hour=13, minute=0, second=0)
    assert _notices(env) == [_FAILED]
    assert len(env.audit.events) == 1


async def test_a_restart_runs_an_occurrence_whose_record_failed_once_more() -> None:
    store = FakeBackupArchiveStore()
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    outage = _RecordsFail(env)
    for tick in range(3):
        await _tick_at(env, _NOW + tick * _TICK)

    # The restart loses the owed record, so the occurrence, still due, runs once
    # more: and only once, however long the record keeps failing. The store has
    # not changed since the archive the first run wrote, so the second run writes
    # none.
    _restart(env)
    restarted_at = _NOW + 3 * _TICK
    for tick in range(3):
        await _tick_at(env, restarted_at + tick * _TICK)
    outage.down = False
    await _tick_at(env, restarted_at + 3 * _TICK)

    assert _archive_attempts(store) == 1
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.SKIPPED, "unchanged", restarted_at, restarted_at)
    ]


async def test_a_schedule_owing_a_record_runs_no_backup_retry_either() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # fails -> arms the retry 30 minutes on
    # The next occurrence comes due before the retry, and runs while the
    # database is down; an edit then moves the schedule's next run out.
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(minutes=10)
    )
    store._missing = False
    outage = _RecordsFail(env)
    await _tick_at(env, _NOW + dt.timedelta(minutes=10))
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)
    assert _archive_attempts(store) == 2

    # The owed success is recorded, and spends the retry it made moot.
    outage.down = False
    await _tick_at(env, retry_at + _TICK)
    assert _archive_attempts(store) == 2
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
    ]


async def test_an_owed_record_of_a_deleted_schedule_is_audited_once_and_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    env = _env()
    schedule = _backup_schedule(env)
    outage = _RecordsFail(env)
    await _tick_at(env, _NOW)
    await env.uow.schedules.delete(schedule.id)

    outage.down = False
    await _tick_at(env, _NOW + _TICK)
    await _tick_at(env, _NOW + 2 * _TICK)

    assert _run_rows(env, schedule) == []
    assert [event.target_id for event in env.audit.events] == [schedule.id.value]
    infos = _lines_naming(caplog, logging.INFO, schedule)
    assert (
        f"schedule {schedule.id.value} was deleted during its run; run not recorded"
        in infos
    )
    assert not [line for line in infos if "owed" in line]


async def test_an_owed_record_once_recorded_is_owed_no_more() -> None:
    store = FakeBackupArchiveStore()
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    outage = _RecordsFail(env)
    await _tick_at(env, _NOW)
    outage.down = False
    await _tick_at(env, _NOW + _TICK)  # records the owed run

    await _tick_at(env, _NOW + 2 * _TICK)
    assert _run_rows(env, schedule) == [(ScheduleRunOutcome.SUCCESS, None, _NOW, _NOW)]

    store.generation += 1  # the store changed, so the next run archives it
    next_at = _NOW.replace(hour=13)
    await _tick_at(env, next_at)
    assert _archive_attempts(store) == 2
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.SUCCESS, None, _NOW, _NOW),
        (ScheduleRunOutcome.SUCCESS, None, next_at, next_at),
    ]


async def test_a_command_whose_record_fails_is_sent_once_until_it_is_recorded() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        cadence=_HOURLY,
        command="say hi",
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    outage = _RecordsFail(env)

    # Every tick is within the late-run grace, so a re-run would be sent.
    for tick in range(5):
        await _tick_at(env, _NOW + tick * _TICK)
    outage.down = False
    await _tick_at(env, _NOW + 5 * _TICK)

    assert [kind for kind, *_ in env.control_plane.dispatched] == ["command"]
    assert _run_rows(env, schedule) == [(ScheduleRunOutcome.SUCCESS, None, _NOW, _NOW)]


async def test_an_owed_failure_arms_its_retry_from_when_it_ran() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    outage = _RecordsFail(env)
    await _tick_at(env, _NOW)
    store._missing = False
    outage.down = False
    await _tick_at(env, _NOW + dt.timedelta(minutes=10))  # records the owed failure

    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at - _TICK)
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]

    await _tick_at(env, retry_at)
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
    ]


async def test_an_owed_success_prunes_per_retention_once_it_is_recorded() -> None:
    env = _env()
    schedule = _backup_schedule(env)
    server = env.uow.servers.by_id[schedule.server_id]
    server.backup_retention = {"keep_last": 1}
    old = _scheduled_backup(env, server, _NOW - dt.timedelta(days=1))
    outage = _RecordsFail(env)
    await _tick_at(env, _NOW)
    assert len(_scheduled_rows(env, server)) == 2

    outage.down = False
    await _tick_at(env, _NOW + _TICK)

    remaining = _scheduled_rows(env, server)
    assert len(remaining) == 1
    assert remaining[0].id != old.id


async def test_a_precondition_skip_whose_record_fails_is_recorded_once_as_decided(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = _env()
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=True,
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    outage = _RecordsFail(env)

    for tick in range(5):
        await _tick_at(env, _NOW + tick * _TICK)
    outage.down = False
    await _tick_at(env, _NOW + 5 * _TICK)

    # Owed like any outcome: recorded with the times it was decided.
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.SKIPPED, "server not running", _NOW, _NOW)
    ]
    assert _lines_naming(caplog, logging.WARNING, schedule) == [
        f"schedule {schedule.id.value}: the skipped run of its backup could not "
        "be recorded; the record is retried each tick, and the backup is not run "
        "again"
    ]


async def test_a_record_owed_for_hours_warns_once_an_hour(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    env = _env()
    schedule = _backup_schedule(env)
    _RecordsFail(env)

    for minutes in range(0, 140, 10):
        await _tick_at(env, _NOW + dt.timedelta(minutes=minutes))

    warnings = _lines_naming(caplog, logging.WARNING, schedule)
    assert len(warnings) == 3
    assert warnings[1:] == [
        f"schedule {schedule.id.value}: the success run of its backup is still "
        f"not recorded, owed for {owed}; the record is retried each tick"
        for owed in ("1:00:00", "2:00:00")
    ]
    debugs = [
        line
        for line in _lines_naming(caplog, logging.DEBUG, schedule)
        if "could not be recorded" in line
    ]
    assert len(debugs) == 11


# A record that commits late advances as if it had committed when its run
# finished, so the occurrences that came due meanwhile follow the missed-run rule.


class _SlowArchiveStore(FakeBackupArchiveStore):
    """An archive that takes ``duration`` of the fake clock."""

    def __init__(self, clock: FakeClock, duration: dt.timedelta) -> None:
        super().__init__()
        self._clock = clock
        self._duration = duration

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        self._clock.set(self._clock.now() + self._duration)
        await super().create_from_current(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


async def test_a_run_advances_to_the_first_occurrence_after_it_finished() -> None:
    clock = FakeClock(_NOW)
    env = _env(
        backup_store=_SlowArchiveStore(clock, dt.timedelta(hours=1)), clock=clock
    )
    schedule = _backup_schedule(env)

    await env.runner.tick()

    # Ran 12:00:30 to 13:00:30: the 13:00 occurrence came due during the run.
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == _NOW.replace(hour=14, minute=0, second=0)


async def test_backups_due_while_a_record_is_owed_coalesce_into_one_catch_up() -> None:
    store = FakeBackupArchiveStore()
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    outage = _RecordsFail(env)
    await _tick_at(env, _NOW)
    await _tick_at(env, _NOW.replace(hour=13, minute=30))
    assert _archive_attempts(store) == 1

    outage.down = False
    store.generation += 1  # the store changed, so the catch-up archives it
    recorded_at = _NOW.replace(hour=14, minute=10, second=20)
    await _tick_at(env, recorded_at)

    # The 13:00 and 14:00 occurrences: one catch-up, neither dropped nor doubled.
    assert _archive_attempts(store) == 2
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.SUCCESS, None, _NOW, _NOW),
        (ScheduleRunOutcome.SUCCESS, None, recorded_at, recorded_at),
    ]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == _NOW.replace(hour=15, minute=0, second=0)


async def test_a_command_due_while_its_record_was_owed_is_skipped_as_too_stale() -> (
    None
):
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        cadence=_HOURLY,
        command="say hi",
        next_run_at=_NOW.replace(minute=0, second=0),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    outage = _RecordsFail(env)
    await _tick_at(env, _NOW)
    await _tick_at(env, _NOW.replace(hour=13, minute=30))

    outage.down = False
    await _tick_at(env, _NOW.replace(hour=14, minute=10, second=20))

    assert [kind for kind, *_ in env.control_plane.dispatched] == ["command"]
    assert _rows(env, schedule) == [
        (ScheduleRunOutcome.SUCCESS, None),
        (ScheduleRunOutcome.SKIPPED, "occurrence too stale"),
    ]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == _NOW.replace(hour=15, minute=0, second=0)


class _RecordAnswerLost:
    """The first COMMIT of a run record applies, then raises.

    As a COMMIT whose answer is lost with its connection does.
    The fake applies each write at once, so raising after the commit leaves them.
    """

    def __init__(self, env: _Env) -> None:
        self.cuts = 0
        self._recording = False
        real_add = env.uow.schedule_runs.add
        real_commit = env.uow.commit

        async def add(run: ScheduleRun) -> None:
            await real_add(run)
            self._recording = True

        async def commit() -> None:
            await real_commit()
            recording, self._recording = self._recording, False
            if recording and not self.cuts:
                self.cuts += 1
                raise ConnectionError("connection lost")

        env.uow.schedule_runs.add = add  # type: ignore[method-assign]
        env.uow.commit = commit  # type: ignore[method-assign]


async def test_an_owed_record_whose_commit_applied_is_written_and_audited_once() -> (
    None
):
    store = FakeBackupArchiveStore(missing=True)  # audited and notified
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    lost = _RecordAnswerLost(env)

    await _tick_at(env, _NOW)
    await _tick_at(env, _NOW + _TICK)  # the owed record is retried
    await _tick_at(env, _NOW + 2 * _TICK)

    assert lost.cuts == 1
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.FAILURE, "action failed", _NOW, _NOW)
    ]
    assert [event.outcome for event in env.audit.events] == [Outcome.ERROR]
    assert _notices(env) == [_FAILED]
    assert env.runner._owed == {}


# The retry ran, so it is spent before its record. A record that raises is owed
# like an occurrence's, without the advance: later ticks record it with the
# retry's own outcome and times, and the retry never runs again.


async def test_a_retry_whose_record_fails_runs_once_and_is_recorded_later() -> None:
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    spy = _SpyPrune(uow=env.uow, backup_store=store, audit=env.audit)
    env.runner.make_prune = lambda: spy
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # arms the retry 30 minutes on
    store._missing = False
    retry_at = _NOW + dt.timedelta(minutes=30)
    outage = _RecordsFail(env)

    for tick in range(3):
        await _tick_at(env, retry_at + tick * _TICK)
    assert _archive_attempts(store) == 2
    outage.down = False
    await _tick_at(env, retry_at + 3 * _TICK)
    await _tick_at(env, retry_at + 4 * _TICK)

    assert _archive_attempts(store) == 2
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.FAILURE, "action failed", _NOW, _NOW),
        (ScheduleRunOutcome.SUCCESS, None, retry_at, retry_at),
    ]
    assert [event.outcome for event in env.audit.events] == [
        Outcome.ERROR,
        Outcome.SUCCESS,
    ]
    assert _notices(env) == [_FAILED, _RECOVERED]
    assert len(spy.calls) == 1
    # A retry never moves next_run_at.
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at == _NOW.replace(hour=13, minute=0, second=0)


async def test_a_failed_retry_whose_record_fails_arms_no_further_retry() -> None:
    store = FakeBackupArchiveStore(missing=True)  # every backup fails
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # arms the retry 30 minutes on
    # Isolate the retry from the next occurrence.
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )
    retry_at = _NOW + dt.timedelta(minutes=30)
    outage = _RecordsFail(env)
    await _tick_at(env, retry_at)
    outage.down = False
    await _tick_at(env, retry_at + _TICK)  # records the owed failure

    await _tick_at(env, retry_at + dt.timedelta(minutes=30))

    assert _archive_attempts(store) == 2
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]


async def test_a_retry_record_whose_commit_applied_is_written_and_audited_once() -> (
    None
):
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    spy = _SpyPrune(uow=env.uow, backup_store=store, audit=env.audit)
    env.runner.make_prune = lambda: spy
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # arms the retry 30 minutes on
    store._missing = False
    retry_at = _NOW + dt.timedelta(minutes=30)
    lost = _RecordAnswerLost(env)  # from the retry's record on

    await _tick_at(env, retry_at)
    await _tick_at(env, retry_at + _TICK)  # the owed record is retried
    await _tick_at(env, retry_at + 2 * _TICK)

    assert lost.cuts == 1
    assert _archive_attempts(store) == 2
    assert _run_rows(env, schedule) == [
        (ScheduleRunOutcome.FAILURE, "action failed", _NOW, _NOW),
        (ScheduleRunOutcome.SUCCESS, None, retry_at, retry_at),
    ]
    assert [event.outcome for event in env.audit.events] == [
        Outcome.ERROR,
        Outcome.SUCCESS,
    ]
    assert _notices(env) == [_FAILED, _RECOVERED]
    assert len(spy.calls) == 1
    assert env.runner._owed == {}


async def test_a_held_retry_skip_whose_commit_applied_is_written_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    bound = dt.timedelta(seconds=60)
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store, deferral_bound=bound)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # arms the retry 30 minutes on
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )
    env.uow.servers.by_id[schedule.server_id].assigned_worker_id = _WORKER
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)  # deferred
    lost = _RecordAnswerLost(env)  # from the skip's record on

    # Past the bound the skip is not owed: the retry stays armed, and the next
    # tick, still held, decides the same skip again.
    past = retry_at + bound + _TICK
    await _tick_at(env, past)
    await _tick_at(env, past + _TICK)
    await _tick_at(env, past + 2 * _TICK)

    assert lost.cuts == 1
    assert _rows(env, schedule)[1:] == [(ScheduleRunOutcome.SKIPPED, "server_assigned")]
    assert len(_gave_up_lines(caplog, schedule)) == 1
    assert env.runner._backup_retry == {}
    assert env.runner._deferred == {}


async def test_a_held_retry_released_after_its_skip_applied_writes_its_own_row() -> (
    None
):
    bound = dt.timedelta(seconds=60)
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store, deferral_bound=bound)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # arms the retry 30 minutes on
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )
    env.uow.servers.by_id[schedule.server_id].assigned_worker_id = _WORKER
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)  # deferred
    lost = _RecordAnswerLost(env)  # from the skip's record on
    past = retry_at + bound + _TICK
    await _tick_at(env, past)  # the skip's record applies, and raises

    # Released: the retry, still armed, runs, and is a run of its own.
    env.uow.servers.by_id[schedule.server_id].assigned_worker_id = None
    store._missing = False
    await _tick_at(env, past + _TICK)

    assert lost.cuts == 1
    assert _archive_attempts(store) == 2
    assert _rows(env, schedule) == [
        (ScheduleRunOutcome.FAILURE, "action failed"),
        (ScheduleRunOutcome.SKIPPED, "server_assigned"),
        (ScheduleRunOutcome.SUCCESS, None),
    ]
    assert env.runner._backup_retry == {}


async def _a_held_retry_whose_skip_applied(
    env: _Env, bound: dt.timedelta
) -> tuple[Schedule, dt.datetime]:
    """A failed backup's retry, held past the bound: its skip's COMMIT applies and
    raises, so the retry stays armed with that skip's id. Returns the schedule and
    the instant of the skip."""

    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # the occurrence fails, and arms its retry
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )
    env.uow.servers.by_id[schedule.server_id].assigned_worker_id = _WORKER
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)  # deferred
    lost = _RecordAnswerLost(env)
    past = retry_at + bound + _TICK
    await _tick_at(env, past)
    assert lost.cuts == 1
    assert _rows(env, schedule)[1:] == [(ScheduleRunOutcome.SKIPPED, "server_assigned")]
    return schedule, past


@pytest.mark.parametrize("route", ["precondition skip", "edit"])
async def test_a_held_retry_given_up_again_a_bound_later_writes_a_second_row(
    route: str,
) -> None:
    bound = dt.timedelta(seconds=60)
    env = _env(backup_store=FakeBackupArchiveStore(missing=True), deferral_bound=bound)
    schedule, past = await _a_held_retry_whose_skip_applied(env, bound)

    # An occurrence comes due with the retry still armed, and ends its deferral.
    occurrence = past + _TICK
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], occurrence
    )
    server = env.uow.servers.by_id[schedule.server_id]
    if route == "precondition skip":
        # The server is starting: the occurrence is skipped on its precondition.
        server.desired_state = DesiredState.RUNNING
        server.observed_state = ObservedState.STARTING
        await _tick_at(env, occurrence)
        server.desired_state = DesiredState.STOPPED
        server.observed_state = ObservedState.STOPPED
    else:
        await _tick_at(env, occurrence)  # deferred
        # An edit moves the occurrence on.
        env.uow.schedules.by_id[schedule.id] = _replace_next_run(
            env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
        )

    # Held again, the retry is deferred afresh and given up a bound later: a
    # second give-up, with a row of its own.
    again = occurrence + _TICK
    await _tick_at(env, again)
    await _tick_at(env, again + bound + _TICK)

    skipped_occurrence = (
        [(ScheduleRunOutcome.SKIPPED, "server transitional")]
        if route == "precondition skip"
        else []
    )
    assert _rows(env, schedule) == [
        (ScheduleRunOutcome.FAILURE, "action failed"),
        (ScheduleRunOutcome.SKIPPED, "server_assigned"),
        *skipped_occurrence,
        (ScheduleRunOutcome.SKIPPED, "server_assigned"),
    ]
    assert env.runner._backup_retry == {}


async def test_a_retry_a_failure_arms_carries_no_earlier_skips_id() -> None:
    bound = dt.timedelta(seconds=60)
    store = FakeBackupArchiveStore(missing=True)  # every backup fails
    env = _env(backup_store=store, deferral_bound=bound)
    schedule, past = await _a_held_retry_whose_skip_applied(env, bound)

    # Released, an occurrence fails and arms a retry of its own.
    env.uow.servers.by_id[schedule.server_id].assigned_worker_id = None
    occurrence = past + _TICK
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], occurrence
    )
    await _tick_at(env, occurrence)

    assert _runs(env, schedule)[2:] == [ScheduleRunOutcome.FAILURE]
    assert env.runner._backup_retry == {
        schedule.id: (occurrence + dt.timedelta(minutes=30), None)
    }


async def test_a_held_occurrence_skip_whose_commit_applied_takes_a_due_retry() -> None:
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # arms the retry 30 minutes on
    retry_at = _NOW + dt.timedelta(minutes=30)

    # An occurrence held from a bound and a tick before the retry is skipped at
    # the retry's own instant, and that skip's COMMIT applies and raises.
    first = retry_at - _DEFERRAL_BOUND - _TICK
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], first
    )
    env.uow.servers.by_id[schedule.server_id].assigned_worker_id = _WORKER
    store._missing = False
    at = first
    while at < retry_at:
        await _tick_at(env, at)
        at += _TICK
    lost = _RecordAnswerLost(env)
    await _tick_at(env, retry_at)
    assert lost.cuts == 1

    # The hold lasts more than another bound: the retry went with the skip.
    at = retry_at + _TICK
    while at <= retry_at + _DEFERRAL_BOUND + 2 * _TICK:
        await _tick_at(env, at)
        at += _TICK

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SKIPPED,
    ]
    assert env.runner._backup_retry == {}


@pytest.mark.parametrize("then", ["edit", "transitional"])
async def test_a_held_occurrence_skip_whose_record_did_not_apply_keeps_a_due_retry(
    then: str,
) -> None:
    store = FakeBackupArchiveStore(missing=True)  # the occurrence fails
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # arms the retry 30 minutes on
    retry_at = _NOW + dt.timedelta(minutes=30)

    # An occurrence held from a bound and a tick before the retry is skipped at
    # the retry's own instant, and that skip's record raises without applying.
    first = retry_at - _DEFERRAL_BOUND - _TICK
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], first
    )
    server = env.uow.servers.by_id[schedule.server_id]
    server.assigned_worker_id = _WORKER
    store._missing = False
    at = first
    while at < retry_at:
        await _tick_at(env, at)
        at += _TICK
    outage = _RecordsFail(env)
    await _tick_at(env, retry_at)
    outage.down = False

    # The next tick does not decide the same skip again, so no row stands for
    # the retry: it runs once the server is released.
    if then == "edit":
        env.uow.schedules.by_id[schedule.id] = _replace_next_run(
            env.uow.schedules.by_id[schedule.id], retry_at + dt.timedelta(days=1)
        )
        server.assigned_worker_id = None
        expected = [(ScheduleRunOutcome.FAILURE, "action failed")]
    else:
        server.observed_state = ObservedState.STOPPING
        await _tick_at(env, retry_at + _TICK)
        server.observed_state = ObservedState.STOPPED
        server.assigned_worker_id = None
        expected = [
            (ScheduleRunOutcome.FAILURE, "action failed"),
            (ScheduleRunOutcome.SKIPPED, "server transitional"),
        ]
    await _tick_at(env, retry_at + 2 * _TICK)

    assert _rows(env, schedule) == [*expected, (ScheduleRunOutcome.SUCCESS, None)]
    assert _archive_attempts(store) == 2
    assert env.runner._backup_retry == {}


async def test_backup_storage_timeout_records_distinguishable_detail() -> None:
    env = _env(backup_store=_StorageTimeoutBackupStore())
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["storage timeout"]


async def test_backup_storage_internal_error_records_sanitized_detail() -> None:
    env = _env(backup_store=_StorageInternalErrorBackupStore())
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    detail = _run_details(env, schedule)[0]
    # A storage category, not the generic fallback, and never the raw endpoint/key that
    # the botocore message carries.
    assert detail == "storage error"
    assert "bucket" not in (detail or "")
    assert "secret-key" not in (detail or "")


async def test_corrupt_backup_records_backup_corrupt_detail() -> None:
    env = _env(backup_store=_CorruptBackupStore())
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["backup corrupt"]


async def test_too_large_backup_records_its_detail_and_is_not_retried() -> None:
    # A working set too large to archive is as deterministic as a corrupt one:
    # re-archiving it fails the same way, so no retry is armed and no second run row
    # follows the retry delay.
    env = _env(backup_store=_TooLargeBackupStore())
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )
    # Past the retry delay, as in the corrupt case below.
    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["backup too large"]


async def test_storage_unavailable_records_distinct_detail() -> None:
    # The run row names the storage outage rather than the generic "action failed", so
    # the toast and the audit say *what* failed.
    env = _env(backup_store=_StorageUnavailableBackupStore())
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["storage unavailable"]


async def test_advance_does_not_resurrect_a_concurrently_disabled_schedule() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    base_factory = env.runner.make_execute

    class _DisableDuringRun(ExecuteScheduleAction):
        """Simulates a CRUD disable landing while the action executes."""

        async def __call__(
            self,
            *,
            server_id: ServerId,
            action: ScheduleAction,
            command: str | None,
            only_when_running: bool | None,
        ) -> ActionResult | Deferred:
            env.uow.schedules.by_id[schedule.id] = replace(
                env.uow.schedules.by_id[schedule.id],
                enabled=False,
                next_run_at=None,
            )
            return await ExecuteScheduleAction.__call__(
                self,
                server_id=server_id,
                action=action,
                command=command,
                only_when_running=only_when_running,
            )

    def _make_disabling() -> ExecuteScheduleAction:
        base = base_factory()
        return _DisableDuringRun(
            uow=base.uow,
            send_command=base.send_command,
            start_server=base.start_server,
            stop_server=base.stop_server,
            restart_server=base.restart_server,
            create_backup=base.create_backup,
        )

    env.runner.make_execute = _make_disabling

    await env.runner.tick()

    # The run itself completed and is recorded, but the bookkeeping advance
    # matched no enabled row: the schedule stays disabled, next_run_at NULL.
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.enabled is False
    assert stored.next_run_at is None


async def test_overdue_backup_fires_exactly_one_catchup() -> None:
    env = _env()
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=2 * _HOUR),  # two periods overdue
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert len(await env.uow.backups.list_for_server(server.id)) == 1
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


async def test_overdue_lifecycle_schedule_does_not_fire_late(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=_NOW - dt.timedelta(seconds=2 * _HOUR),  # hours past the grace
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    # Not executed, and last_run is untouched.
    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.last_run_at is None
    assert stored.next_run_at is not None and stored.next_run_at > _NOW
    stale_logs = [r for r in caplog.records if "too stale" in r.message]
    assert len(stale_logs) == 0  # "too stale" is in the run detail, not the log
    skip_logs = [r for r in caplog.records if "skipping" in r.message]
    assert len(skip_logs) == 1


async def test_lifecycle_schedule_at_the_grace_boundary_still_fires() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - LATE_RUN_GRACE,  # exactly at the staleness boundary
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert [k for k, *_ in env.control_plane.dispatched] == ["command"]
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]


async def test_lifecycle_schedule_just_past_the_grace_does_not_fire() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - LATE_RUN_GRACE - dt.timedelta(seconds=1),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


async def test_two_due_schedules_on_different_servers_run_concurrently() -> None:
    """Schedules on distinct servers are dispatched concurrently."""
    env = _env()
    server_a = _running_server()
    server_b = _running_server()
    sched_a = _schedule(
        server_a,
        action=ScheduleAction.COMMAND,
        command="say a",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    sched_b = _schedule(
        server_b,
        action=ScheduleAction.COMMAND,
        command="say b",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server_a)
    env.uow.servers.seed(server_b)
    env.uow.schedules.seed(sched_a)
    env.uow.schedules.seed(sched_b)

    in_flight: set[ServerId] = set()
    max_concurrent = 0
    original_factory = env.runner.make_execute

    def _tracking_factory() -> ExecuteScheduleAction:
        base = original_factory()

        class _Track(ExecuteScheduleAction):
            async def __call__(
                self,
                *,
                server_id: ServerId,
                action: ScheduleAction,
                command: str | None,
                only_when_running: bool | None,
            ) -> ActionResult | Deferred:
                nonlocal max_concurrent
                in_flight.add(server_id)
                max_concurrent = max(max_concurrent, len(in_flight))
                await asyncio.sleep(0)  # let the other server's run enter
                result = await ExecuteScheduleAction.__call__(
                    self,
                    server_id=server_id,
                    action=action,
                    command=command,
                    only_when_running=only_when_running,
                )
                in_flight.discard(server_id)
                return result

        return _Track(
            uow=base.uow,
            send_command=base.send_command,
            start_server=base.start_server,
            stop_server=base.stop_server,
            restart_server=base.restart_server,
            create_backup=base.create_backup,
        )

    env.runner.make_execute = _tracking_factory

    await env.runner.tick()

    assert max_concurrent == 2
    assert _runs(env, sched_a) == [ScheduleRunOutcome.SUCCESS]
    assert _runs(env, sched_b) == [ScheduleRunOutcome.SUCCESS]


async def test_same_server_schedules_run_serially() -> None:
    """Two schedules on the same server are executed one after the other."""
    env = _env()
    server = _running_server()
    sched_a = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say a",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    sched_b = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say b",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(sched_a)
    env.uow.schedules.seed(sched_b)

    in_flight_count: list[int] = []
    in_flight: set[ScheduleId] = set()
    original_factory = env.runner.make_execute

    def _tracking_factory() -> ExecuteScheduleAction:
        base = original_factory()

        class _Track(ExecuteScheduleAction):
            async def __call__(
                self,
                *,
                server_id: ServerId,
                action: ScheduleAction,
                command: str | None,
                only_when_running: bool | None,
            ) -> ActionResult | Deferred:
                key = ScheduleId(uuid.uuid4())  # unique per call
                in_flight.add(key)
                in_flight_count.append(len(in_flight))
                await asyncio.sleep(0)
                result = await ExecuteScheduleAction.__call__(
                    self,
                    server_id=server_id,
                    action=action,
                    command=command,
                    only_when_running=only_when_running,
                )
                in_flight.discard(key)
                return result

        return _Track(
            uow=base.uow,
            send_command=base.send_command,
            start_server=base.start_server,
            stop_server=base.stop_server,
            restart_server=base.restart_server,
            create_backup=base.create_backup,
        )

    env.runner.make_execute = _tracking_factory

    await env.runner.tick()

    assert len(in_flight_count) == 2
    assert max(in_flight_count) == 1
    assert _runs(env, sched_a) == [ScheduleRunOutcome.SUCCESS]
    assert _runs(env, sched_b) == [ScheduleRunOutcome.SUCCESS]


async def test_concurrent_cap_limits_parallel_executions() -> None:
    """With 5 servers' restarts due, at most _MAX_CONCURRENT_RUNS (4) run at once."""
    from mc_server_dashboard_api.servers.application.schedule_runner import (
        _MAX_CONCURRENT_RUNS,
    )

    env = _env()
    servers = [_running_server() for _ in range(5)]
    schedules = []
    for srv in servers:
        sched = _schedule(
            srv,
            action=ScheduleAction.RESTART,
            next_run_at=_NOW - dt.timedelta(seconds=10),
        )
        env.uow.servers.seed(srv)
        env.uow.schedules.seed(sched)
        schedules.append(sched)

    max_concurrent = 0
    in_flight = 0
    original_factory = env.runner.make_execute

    def _tracking_factory() -> ExecuteScheduleAction:
        base = original_factory()

        class _Track(ExecuteScheduleAction):
            async def __call__(
                self,
                *,
                server_id: ServerId,
                action: ScheduleAction,
                command: str | None,
                only_when_running: bool | None,
            ) -> ActionResult | Deferred:
                nonlocal max_concurrent, in_flight
                in_flight += 1
                max_concurrent = max(max_concurrent, in_flight)
                await asyncio.sleep(0)  # yield to let all allowed tasks enter
                result = await ExecuteScheduleAction.__call__(
                    self,
                    server_id=server_id,
                    action=action,
                    command=command,
                    only_when_running=only_when_running,
                )
                in_flight -= 1
                return result

        return _Track(
            uow=base.uow,
            send_command=base.send_command,
            start_server=base.start_server,
            stop_server=base.stop_server,
            restart_server=base.restart_server,
            create_backup=base.create_backup,
        )

    env.runner.make_execute = _tracking_factory

    await env.runner.tick()

    assert max_concurrent <= _MAX_CONCURRENT_RUNS
    for sched in schedules:
        assert _runs(env, sched) == [ScheduleRunOutcome.SUCCESS]


async def test_exception_in_one_server_group_does_not_stop_others() -> None:
    """One server's exception does not stop another server's schedule."""
    env = _env()
    server_a = _running_server()
    server_b = _running_server()
    boom = _schedule(
        server_a,
        action=ScheduleAction.STOP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    ok = _schedule(
        server_b,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server_a)
    env.uow.servers.seed(server_b)
    env.uow.schedules.seed(boom)
    env.uow.schedules.seed(ok)

    base_factory = env.runner.make_execute

    def _make_boom() -> ExecuteScheduleAction:
        base = base_factory()
        return _BoomExecute(
            uow=base.uow,
            send_command=base.send_command,
            start_server=base.start_server,
            stop_server=base.stop_server,
            restart_server=base.restart_server,
            create_backup=base.create_backup,
        )

    env.runner.make_execute = _make_boom

    await env.runner.tick()

    assert _runs(env, ok) == [ScheduleRunOutcome.SUCCESS]
    advanced = env.uow.schedules.by_id[ok.id].next_run_at
    assert advanced is not None and advanced > _NOW


# The poll lists a tie in id order, and an id is random. Fixed here so that the
# start, stop or restart sorts first in the poll, as half of such pairs do.
_POLLED_FIRST = ScheduleId(uuid.UUID(int=1))
_POLLED_SECOND = ScheduleId(uuid.UUID(int=2))


@pytest.mark.parametrize(
    "lifecycle_lead",
    [
        pytest.param(dt.timedelta(0), id="tie"),
        pytest.param(dt.timedelta(seconds=3), id="lifecycle-3s-earlier"),
    ],
)
@pytest.mark.parametrize(
    ("make_server", "action", "lifecycle", "dispatched"),
    [
        pytest.param(
            _running_server,
            ScheduleAction.BACKUP,
            ScheduleAction.RESTART,
            ["snapshot", "restart"],
            id="backup-restart",
        ),
        pytest.param(
            _running_server,
            ScheduleAction.BACKUP,
            ScheduleAction.STOP,
            # The stop's own final snapshot follows it.
            ["snapshot", "stop", "snapshot"],
            id="backup-stop",
        ),
        pytest.param(
            _running_server,
            ScheduleAction.COMMAND,
            ScheduleAction.RESTART,
            ["command", "restart"],
            id="command-restart",
        ),
        pytest.param(
            _running_server,
            ScheduleAction.COMMAND,
            ScheduleAction.STOP,
            ["command", "stop", "snapshot"],
            id="command-stop",
        ),
        # A backup of a server at rest dispatches nothing: only its outcome
        # tells the order, since the start leaves the server transitional.
        pytest.param(
            _stopped_server,
            ScheduleAction.BACKUP,
            ScheduleAction.START,
            ["hydrate", "start"],
            id="backup-start",
        ),
    ],
)
async def test_a_command_or_backup_runs_before_a_lifecycle_action_due_in_its_tick(
    make_server: Callable[[], Server],
    action: ScheduleAction,
    lifecycle: ScheduleAction,
    dispatched: list[str],
    lifecycle_lead: dt.timedelta,
) -> None:
    env = _env(control_plane=FakeControlPlane(place_to=_WORKER))
    server = make_server()
    due = _NOW - dt.timedelta(seconds=10)
    first = replace(
        _schedule(
            server,
            action=action,
            command="say hi" if action is ScheduleAction.COMMAND else None,
            # A backup of a stopped server needs the option off; elsewhere it
            # keeps the API default, on.
            only_when_running=False if lifecycle is ScheduleAction.START else None,
            next_run_at=due,
        ),
        id=_POLLED_SECOND,
    )
    then = replace(
        _schedule(server, action=lifecycle, next_run_at=due - lifecycle_lead),
        id=_POLLED_FIRST,
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(first)
    env.uow.schedules.seed(then)

    await env.runner.tick()

    assert [kind for kind, _, _ in env.control_plane.dispatched] == dispatched
    assert _rows(env, first) == [(ScheduleRunOutcome.SUCCESS, None)]
    assert _rows(env, then) == [(ScheduleRunOutcome.SUCCESS, None)]


async def test_listing_time_stale_schedule_still_fires() -> None:
    """A schedule that became due after the previous tick is not dropped.

    Tick at T0, schedule due at T0+1min, next tick at T0+10min: the schedule is more
    than LATE_RUN_GRACE late, but it became due after the previous tick started, so it
    fires.
    """
    env = _env()
    server = _running_server()
    env.uow.servers.seed(server)

    t0 = _NOW
    due_at = t0 + dt.timedelta(minutes=1)  # becomes due 1 minute after T0
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(_HOUR),
        next_run_at=due_at,
    )
    env.uow.schedules.seed(schedule)

    env.clock.set(t0)
    await env.runner.tick()
    assert _runs(env, schedule) == []

    env.clock.set(t0 + dt.timedelta(minutes=10))
    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]


async def test_first_tick_with_stale_schedule_is_skipped() -> None:
    """On the very first tick (prev_tick_at=None), stale schedules are skipped."""
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - LATE_RUN_GRACE - dt.timedelta(seconds=1),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


async def test_failed_backup_retries_once_then_waits_for_next_occurrence() -> None:
    store = FakeBackupArchiveStore(missing=True)  # every backup fails
    env = _env(backup_store=store)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # scheduled occurrence fails -> arms a retry
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert len(env.notifier.notifications) == 1
    # Push the next occurrence out of the way, so only the retry can come due below.
    far = _NOW + dt.timedelta(days=1)
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], far
    )
    next_run_after_failure = far

    env.clock.set(_NOW + dt.timedelta(minutes=29))
    await env.runner.tick()
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]

    # The retry fires once, fails, is recorded, and does NOT advance next_run_at (it is
    # a catch-up, not a scheduled occurrence).
    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]
    # The retry's FAILURE belongs to the same incident as the occurrence's, so it does
    # not notify again.
    assert len(env.notifier.notifications) == 1
    assert env.uow.schedules.by_id[schedule.id].next_run_at == next_run_after_failure

    # The retry is one-shot: a later tick fires no further retry.
    env.clock.set(_NOW + dt.timedelta(minutes=45))
    await env.runner.tick()
    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]


async def test_successful_retry_clears_retry_and_is_not_notified() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # fails, arms retry
    store._missing = False  # the retry will now succeed
    # Isolate the retry from the interval grid (see the retry test above).
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
    ]
    # The original failure notified once; the retry's success ends the incident, with
    # one recovery notification.
    assert len(env.notifier.notifications) == 2
    assert env.notifier.notifications[0][1] == "schedule_failed"
    assert env.notifier.notifications[1][1] == "schedule_recovered"


async def test_a_retry_whose_claim_raises_stays_armed_for_a_later_tick(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # fails, arms the retry
    store._missing = False
    # Isolate the retry from the interval grid (see the retry test above).
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    # The retry's claim cannot read the row for three ticks, as on a database
    # still down.
    caplog.set_level(logging.DEBUG)
    real_lock = env.uow.schedules.lock
    failures = [RuntimeError("database down")] * 3

    async def failing_lock(schedule_id: ScheduleId) -> Schedule | None:
        if failures:
            raise failures.pop()
        return await real_lock(schedule_id)

    env.uow.schedules.lock = failing_lock  # type: ignore[method-assign]
    retry_at = _NOW + dt.timedelta(minutes=30)
    for tick in range(3):
        await _tick_at(env, retry_at + tick * _TICK)
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]

    await _tick_at(env, retry_at + 3 * _TICK)

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
    ]
    # A WARNING with its traceback on the first failing tick, DEBUG on the
    # later ones, and no ERROR: the claim failure is not the tick's.
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and str(schedule.id.value) in record.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert [
        line
        for line in _lines_naming(caplog, logging.DEBUG, schedule)
        if "could not be claimed" in line
    ] == [
        f"schedule {schedule.id.value}: its backup retry still could not be "
        "claimed; it is kept for the next tick"
    ] * 2
    assert _lines_naming(caplog, logging.ERROR, schedule) == []


async def test_a_retry_whose_server_read_raises_stays_armed_for_a_later_tick() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # fails, arms the retry
    store._missing = False

    # The retry is claimed, but its first read of the server raises, as on a
    # database going down between the two: nothing was attempted.
    real_get = env.uow.servers.get_by_id
    failures = [RuntimeError("database down")]

    async def failing_get(server_id: ServerId) -> Server | None:
        if failures:
            raise failures.pop()
        return await real_get(server_id)

    env.uow.servers.get_by_id = failing_get  # type: ignore[method-assign]
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]

    await _tick_at(env, retry_at + _TICK)

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
    ]


async def test_a_retry_claimed_while_its_schedule_is_disabled_is_spent() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    schedule = _backup_schedule(env)
    await _tick_at(env, _NOW)  # fails, arms the retry
    store._missing = False
    env.uow.schedules.by_id[schedule.id] = replace(
        env.uow.schedules.by_id[schedule.id], enabled=False, next_run_at=None
    )
    retry_at = _NOW + dt.timedelta(minutes=30)
    await _tick_at(env, retry_at)

    # Enabled again before its next occurrence: the spent retry does not run.
    env.uow.schedules.by_id[schedule.id] = replace(
        env.uow.schedules.by_id[schedule.id],
        enabled=True,
        next_run_at=_NOW + dt.timedelta(days=1),
    )
    await _tick_at(env, retry_at + _TICK)

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]


class _Fails:
    """Makes ``owner.<name>`` raise while ``down`` is set, as a database outage."""

    def __init__(self, owner: object, name: str) -> None:
        self.down = False
        real = getattr(owner, name)

        async def call(*args: object, **kwargs: object) -> object:
            if self.down:
                raise RuntimeError("database down")
            return await real(*args, **kwargs)

        setattr(owner, name, call)


async def _a_retry_whose_claim_raised(
    env: _Env, store: FakeBackupArchiveStore
) -> tuple[Schedule, _Fails]:
    """A failed backup whose retry's claim raised at 12:30:30, so it stays armed."""

    schedule = _backup_schedule(env)
    claim = _Fails(env.uow.schedules, "lock")
    await _tick_at(env, _NOW)  # fails, arms the retry
    claim.down = True
    await _tick_at(env, _NOW + dt.timedelta(minutes=30))
    claim.down = False
    store._missing = False
    return schedule, claim


async def test_a_retry_claim_raising_after_one_that_returned_warns_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    schedule, claim = await _a_retry_whose_claim_raised(env, store)

    # The next claim returns, but the server read raises: the retry stays armed
    # at the same instant. A claim that raises after it is a new failure.
    read = _Fails(env.uow.servers, "get_by_id")
    read.down = True
    await _tick_at(env, _NOW + dt.timedelta(minutes=30) + _TICK)
    read.down, claim.down = False, True
    await _tick_at(env, _NOW + dt.timedelta(minutes=30) + 2 * _TICK)

    warnings = [
        line
        for line in _lines_naming(caplog, logging.WARNING, schedule)
        if "could not be claimed" in line
    ]
    assert len(warnings) == 2


async def test_an_unclaimed_retry_superseded_by_a_success_is_forgotten() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    await _a_retry_whose_claim_raised(env, store)

    await _tick_at(env, _NOW.replace(hour=13))

    assert env.runner._backup_retry == {}
    assert env.runner._retry_unclaimed == {}


async def test_an_unclaimed_retry_is_forgotten_with_its_deleted_schedule() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    await _a_retry_whose_claim_raised(env, store)

    # The 13:00 occurrence is claimed, and its schedule deleted before its record.
    real_lock = env.uow.schedules.lock

    async def lock_then_delete(schedule_id: ScheduleId) -> Schedule | None:
        found = await real_lock(schedule_id)
        env.uow.schedules.by_id.pop(schedule_id, None)
        return found

    env.uow.schedules.lock = lock_then_delete  # type: ignore[method-assign]
    await _tick_at(env, _NOW.replace(hour=13))

    assert env.runner._backup_retry == {}
    assert env.runner._retry_unclaimed == {}


async def test_an_unclaimed_retry_goes_with_a_held_occurrence_skip() -> None:
    store = FakeBackupArchiveStore(missing=True)
    bound = dt.timedelta(seconds=60)
    env = _env(backup_store=store, deferral_bound=bound)
    schedule, _claim = await _a_retry_whose_claim_raised(env, store)

    # The 13:00 occurrence is held past the bound, with the retry due all along.
    env.uow.servers.by_id[schedule.server_id].assigned_worker_id = _WORKER
    at = _NOW.replace(hour=13, second=0)
    while at <= _NOW.replace(hour=13, second=0) + bound + _TICK:
        await _tick_at(env, at)
        at += _TICK

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SKIPPED,
    ]
    assert env.runner._backup_retry == {}
    assert env.runner._retry_unclaimed == {}


async def test_corrupt_backup_failure_is_not_retried() -> None:
    # A BackupCorruptError is deterministic: re-archiving the same corrupt working set
    # fails the same way, so the one-shot retry must NOT be armed. The absence of a
    # second run row after the retry delay is the signal. The notification count is not:
    # a second failure of the same incident would not notify either.
    env = _env(backup_store=_CorruptBackupStore())
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # corrupt-triggered FAILURE; deterministic -> no retry
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert len(env.notifier.notifications) == 1
    # Push the next occurrence out of the way, so only a retry could add a second run
    # row.
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    # Past the retry delay.
    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert len(env.notifier.notifications) == 1


class _TimesOut(FakeControlPlane):
    """Times out each dispatch of the given kinds, as the adapter reports it.

    The control-plane adapter turns a ``CommandTimedOutError`` into a
    ``WorkerUnavailableError`` flagged ``upload_may_be_live``: the command was not
    answered in time on a healthy session, so the Worker may still apply it.
    """

    def __init__(self, *kinds: str, place_to: WorkerId | None = None) -> None:
        super().__init__(place_to=place_to)
        self._timing_out = set(kinds)

    async def _record(
        self, kind: str, worker_id: WorkerId, server_id: ServerId
    ) -> CommandOutcome:
        if kind in self._timing_out:
            self.dispatched.append((kind, worker_id, server_id))
            raise WorkerUnavailableError(str(worker_id.value), upload_may_be_live=True)
        return await super()._record(kind, worker_id, server_id)


@pytest.mark.parametrize(
    ("action", "command"),
    [
        (ScheduleAction.COMMAND, "say hi"),
        (ScheduleAction.STOP, None),
        (ScheduleAction.RESTART, None),
    ],
)
async def test_a_timed_out_dispatch_records_an_unknown_outcome(
    action: ScheduleAction, command: str | None
) -> None:
    # The command, stop or restart was not answered in time, so it may still have
    # run: recorded as unknown, not as a failure.
    env = _env(control_plane=_TimesOut(action.value))
    server = _running_server()
    schedule = _schedule(
        server,
        action=action,
        command=command,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    assert _run_details(env, schedule) == ["worker timed out"]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


@pytest.mark.parametrize(
    ("action", "command"),
    [
        (ScheduleAction.COMMAND, "say hi"),
        (ScheduleAction.STOP, None),
        (ScheduleAction.RESTART, None),
    ],
)
async def test_a_worker_not_connected_at_dispatch_records_a_failure(
    action: ScheduleAction, command: str | None
) -> None:
    # Nothing was queued: the adapter leaves both flags unset for a Worker with no live
    # session, so the command definitely did not run: a failure, not unknown.
    env = _env(control_plane=FakeControlPlane(unavailable_kinds={action.value}))
    server = _running_server()
    schedule = _schedule(
        server,
        action=action,
        command=command,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["worker unavailable"]


async def test_an_unknown_outcome_is_audited_as_an_error_and_not_called_failed() -> (
    None
):
    env = _env(control_plane=_TimesOut("command"))
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert [e.outcome for e in env.audit.events] == [Outcome.ERROR]
    assert len(env.notifier.notifications) == 1
    _server_id, _kind, _action, outcome, detail = env.notifier.notifications[0]
    assert outcome is ScheduleRunOutcome.UNKNOWN
    assert detail == "worker timed out"


async def test_a_start_whose_start_command_timed_out_is_unknown() -> None:
    # The start was sent, so StartServer keeps the intent and the assignment for
    # the reconciler: the server may well come up.
    env = _env(control_plane=_TimesOut("start", place_to=_WORKER))
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.RUNNING
    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]


async def test_a_scheduled_start_of_a_server_whose_creation_did_not_finish_failed() -> (
    None
):
    # The refusal is the server's own state, not a state change
    # that raced the runner, so the occurrence is a failure, not a skip.
    env = _env(control_plane=FakeControlPlane(place_to=_WORKER))
    server = _stopped_server()
    server.creation_incomplete = True
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]


async def test_a_start_whose_hydrate_timed_out_is_unknown() -> None:
    # The hydrate runs before the start command, so the start was never sent, but
    # its lost answer may have said an instance runs on the Worker. StartServer
    # keeps the intent and the assignment, so the start may happen.
    env = _env(control_plane=_TimesOut("hydrate", place_to=_WORKER))
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.RUNNING
    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    assert _run_details(env, schedule) == ["worker timed out"]


async def test_a_backup_whose_snapshot_timed_out_failed_and_retries_once() -> None:
    # CreateBackup archives only after the snapshot returns, so a snapshot that
    # timed out leaves no backup behind, whatever the Worker does with it later.
    # The occurrence failed, and its one-shot retry is the only backup it gets.
    store = FakeBackupArchiveStore()
    env = _env(control_plane=_TimesOut("snapshot"), backup_store=store)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["worker timed out"]
    assert env.uow.backups.by_id == {}
    assert store.archives == set()
    # Isolate the retry from the interval grid (see the retry tests above).
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]


async def test_a_backup_whose_worker_disconnected_still_fails_and_retries() -> None:
    # The snapshot reached no Worker, so there is no backup: a failure.
    env = _env(control_plane=FakeControlPlane(unavailable_kinds={"snapshot"}))
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["worker unavailable"]
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]


async def test_an_expired_backup_snapshot_fails_and_retries() -> None:
    # EXPIRED means the Worker definitely did not take the snapshot:
    # a failure, and the one-shot retry still follows.
    env = _env(
        control_plane=FakeControlPlane(
            outcomes={"snapshot": CommandOutcome(status=CommandStatus.EXPIRED)}
        )
    )
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["command_expired"]
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]


class _SessionEnds(FakeControlPlane):
    """Ends the Worker's session while each dispatch of the given kinds awaits
    its answer, as the adapter reports it: a ``WorkerUnavailableError`` flagged
    ``session_ended_in_flight``. The command may have run before the session
    ended."""

    def __init__(self, *kinds: str, place_to: WorkerId | None = None) -> None:
        super().__init__(place_to=place_to)
        self._ending = set(kinds)

    async def _record(
        self, kind: str, worker_id: WorkerId, server_id: ServerId
    ) -> CommandOutcome:
        if kind in self._ending:
            self.dispatched.append((kind, worker_id, server_id))
            raise WorkerUnavailableError(
                str(worker_id.value), session_ended_in_flight=True
            )
        return await super()._record(kind, worker_id, server_id)


@pytest.mark.parametrize(
    ("action", "command"),
    [
        (ScheduleAction.COMMAND, "say hi"),
        (ScheduleAction.STOP, None),
        (ScheduleAction.RESTART, None),
    ],
)
async def test_a_dispatch_whose_session_ended_records_an_unknown_outcome(
    action: ScheduleAction, command: str | None
) -> None:
    # The Worker's session ended while the command awaited its answer: it may
    # have run before the disconnect, so it is unknown, not a failure.
    env = _env(control_plane=_SessionEnds(action.value))
    server = _running_server()
    schedule = _schedule(
        server,
        action=action,
        command=command,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    assert _run_details(env, schedule) == ["worker disconnected"]


async def test_a_backup_whose_session_ended_at_the_snapshot_still_fails() -> None:
    # The snapshot may have run before the disconnect, but CreateBackup archives
    # only after it returns, so no backup exists: a failure, named for its cause.
    env = _env(control_plane=_SessionEnds("snapshot"))
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["worker disconnected"]
    assert env.uow.backups.by_id == {}


async def test_a_start_the_worker_answered_busy_is_unknown() -> None:
    # BUSY refuses this start command but leaves the intent and the assignment
    # standing, and the reconciler starts the server once the Worker settles.
    env = _env(
        control_plane=FakeControlPlane(
            place_to=_WORKER,
            outcomes={"start": CommandOutcome(status=CommandStatus.BUSY)},
        )
    )
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.RUNNING
    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    assert _run_details(env, schedule) == ["worker_busy"]


class _UploadsStayInFlight(FakeStoreGenerationReader):
    """A store whose Worker's uploads are still in flight when the wait runs out."""

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        return False


async def test_a_start_whose_wait_for_the_workers_uploads_ran_out_is_unknown() -> None:
    # No hydrate was sent, but StartServer keeps the intent and the Worker, and
    # the reconciler retries the start there once the upload has landed.
    # The run names why.
    env = _env(
        control_plane=FakeControlPlane(place_to=_WORKER),
        store_generation=_UploadsStayInFlight(),
    )
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    row = env.uow.servers.by_id[server.id]
    assert (row.desired_state, row.assigned_worker_id) == (
        DesiredState.RUNNING,
        _WORKER,
    )
    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    assert _run_details(env, schedule) == ["upload_in_flight"]


@pytest.mark.parametrize(
    ("control_plane", "detail"),
    [
        (_SessionEnds("start", place_to=_WORKER), "worker disconnected"),
        (
            FakeControlPlane(place_to=_WORKER, unavailable_kinds={"start"}),
            "worker unavailable",
        ),
    ],
    ids=["session-ended", "not-connected"],
)
async def test_a_start_whose_worker_dropped_at_the_start_command_is_unknown(
    control_plane: FakeControlPlane, detail: str
) -> None:
    # StartServer keeps the intent and the assignment once it reaches the start
    # command, whether or not the command left the API, so the reconciler
    # redispatches it when the Worker is back.
    env = _env(control_plane=control_plane)
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.RUNNING
    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    assert _run_details(env, schedule) == [detail]


async def test_a_start_its_pinned_worker_refuses_failed_and_names_why() -> None:
    # A pinned server is placed only on its Worker. The start wrote
    # nothing, so the occurrence definitely did not run.
    pinned = WorkerId(uuid.uuid4())
    env = _env(
        control_plane=FakeControlPlane(
            place_to=_WORKER, pin_refusals={pinned: PinnedWorkerState.FULL}
        )
    )
    server = _stopped_server()
    server.pinned_worker_id = pinned
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.STOPPED
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["pinned worker unavailable"]


def _hold_torn(server: Server) -> None:
    server.working_set_torn_worker_id = _WORKER


def _hold_creation_incomplete(server: Server) -> None:
    server.creation_incomplete = True


@pytest.mark.parametrize(
    ("hold", "detail"),
    [
        (_hold_torn, "working_set_torn"),
        (_hold_creation_incomplete, "creation_incomplete"),
    ],
    ids=["working-set-torn", "creation-incomplete"],
)
async def test_a_start_of_a_held_server_failed_and_names_why(
    hold: Callable[[Server], None], detail: str
) -> None:
    # A Worker holds the server's working set torn, or its creation did not finish, so
    # the start is refused before anything is written. The run names the refusal as the
    # HTTP start does.
    env = _env(control_plane=FakeControlPlane(place_to=_WORKER))
    server = _stopped_server()
    hold(server)
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.STOPPED
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == [detail]


@pytest.mark.parametrize(
    ("missing", "detail"),
    [
        ({"file_store": FakeFileStore()}, "eula_not_accepted"),
        ({"jar_provisioner": FakeJarProvisioner(fail=True)}, "jar_unavailable"),
    ],
    ids=["eula", "jar"],
)
async def test_a_start_refused_for_something_missing_names_it_in_run_and_notice(
    missing: dict[str, Any], detail: str
) -> None:
    # The run and the notice carry the reason the HTTP start answers.
    env = _env(control_plane=FakeControlPlane(place_to=_WORKER))
    make_execute = env.runner.make_execute

    def refused() -> ExecuteScheduleAction:
        execute = make_execute()
        return replace(execute, start_server=replace(execute.start_server, **missing))

    env.runner.make_execute = refused
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _rows(env, schedule) == [(ScheduleRunOutcome.FAILURE, detail)]
    [notice] = env.notifier.notifications
    assert detail in notice


async def test_a_start_the_worker_refused_failed() -> None:
    # A refusal StartServer compensates reverts the intent: the start definitely
    # did not happen and will not.
    env = _env(
        control_plane=FakeControlPlane(
            place_to=_WORKER,
            outcomes={"start": CommandOutcome(status=CommandStatus.PORT_CONFLICT)},
        )
    )
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.STOPPED
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]


class _ReadsFail(FakeServerRepository):
    """A server store whose reads raise once ``failing`` is set, as in an outage."""

    failing = False

    async def get_by_id(self, server_id: ServerId) -> Server | None:
        if self.failing:
            raise ConnectionError("database unavailable")
        return await super().get_by_id(server_id)


class _BusyStartThenReadsFail(FakeControlPlane):
    """Answers the start ``BUSY``, then fails every later server read."""

    def __init__(self, servers: _ReadsFail) -> None:
        super().__init__(
            place_to=_WORKER,
            outcomes={"start": CommandOutcome(status=CommandStatus.BUSY)},
        )
        self._servers = servers

    async def _record(
        self, kind: str, worker_id: WorkerId, server_id: ServerId
    ) -> CommandOutcome:
        outcome = await super()._record(kind, worker_id, server_id)
        if kind == "start":
            self._servers.failing = True
        return outcome


async def test_a_start_whose_outcome_check_raised_fails_and_advances() -> None:
    # The start's row re-read decides unknown from failure. When it raises, the
    # occurrence is still recorded and advanced, or it would re-execute every tick.
    servers = _ReadsFail()
    env = _env(control_plane=_BusyStartThenReadsFail(servers))
    env.uow.servers = servers
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["outcome check failed"]
    stored = env.uow.schedules.by_id[schedule.id]
    assert stored.next_run_at is not None and stored.next_run_at > _NOW


class _NextReadFails(FakeServerRepository):
    """A server store whose next read raises once ``fail_next`` is set."""

    fail_next = False

    async def get_by_id(self, server_id: ServerId) -> Server | None:
        if self.fail_next:
            self.fail_next = False
            raise DatabaseConnectError("database unavailable")
        return await super().get_by_id(server_id)


class _StartsThenNextReadFails(FakeControlPlane):
    """Runs the start, then fails the next server read once."""

    def __init__(self, servers: _NextReadFails) -> None:
        super().__init__(place_to=_WORKER)
        self._servers = servers

    async def _record(
        self, kind: str, worker_id: WorkerId, server_id: ServerId
    ) -> CommandOutcome:
        outcome = await super()._record(kind, worker_id, server_id)
        if kind == "start":
            self._servers.fail_next = True
        return outcome


async def test_a_start_the_worker_ran_succeeds_though_a_read_after_it_fails() -> None:
    # The Worker ran the start, so the occurrence succeeded: a read after the launch,
    # which only a response body needs, must not turn it into a failure.
    servers = _NextReadFails()
    env = _env(control_plane=_StartsThenNextReadFails(servers))
    env.uow.servers = servers
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.START,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert [kind for kind, *_ in env.control_plane.dispatched] == ["hydrate", "start"]
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]


async def test_a_stop_the_worker_answered_busy_is_unknown() -> None:
    # BUSY refuses this stop command, but StopServer never reverts its intent:
    # desired=stopped stands, which the reconciler converges.
    env = _env(
        control_plane=FakeControlPlane(
            outcomes={"stop": CommandOutcome(status=CommandStatus.BUSY)}
        )
    )
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.uow.servers.by_id[server.id].desired_state is DesiredState.STOPPED
    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    assert _run_details(env, schedule) == ["worker_busy"]


@pytest.mark.parametrize(
    ("action", "command", "status", "detail"),
    [
        (ScheduleAction.STOP, None, CommandStatus.INTERNAL, "dispatch failed"),
        (ScheduleAction.STOP, None, CommandStatus.EXPIRED, "command_expired"),
        (ScheduleAction.RESTART, None, CommandStatus.BUSY, "worker_busy"),
        (ScheduleAction.COMMAND, "say hi", CommandStatus.BUSY, "worker_busy"),
    ],
    ids=["stop-internal", "stop-expired", "restart-busy", "command-busy"],
)
async def test_a_refusal_other_than_a_busy_stop_still_fails(
    action: ScheduleAction, command: str | None, status: CommandStatus, detail: str
) -> None:
    # Only a busy stop leaves a refused action owed: nothing re-sends a refused
    # restart or command, and a stop the Worker refused otherwise is a settled
    # failure the run history names.
    env = _env(
        control_plane=FakeControlPlane(
            outcomes={action.value: CommandOutcome(status=status)}
        )
    )
    server = _running_server()
    schedule = _schedule(
        server,
        action=action,
        command=command,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == [detail]


def _notices(env: _Env) -> list[tuple[str, ScheduleRunOutcome | None]]:
    return [
        (kind, outcome)
        for _server_id, kind, _action, outcome, _detail in env.notifier.notifications
    ]


_FAILED = ("schedule_failed", ScheduleRunOutcome.FAILURE)
_UNKNOWN = ("schedule_failed", ScheduleRunOutcome.UNKNOWN)
_RECOVERED = ("schedule_recovered", None)


async def test_a_failure_after_an_unknown_outcome_notifies_once_more() -> None:
    # The incident escalates from "may have run" to "failed", which the operator must
    # hear about. Within each level a repeat is silent, and one success ends the
    # incident: the next failure is a new one and notifies again.
    control_plane = _TimesOut("command")
    env = _env(control_plane=control_plane)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(60),
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # unknown
    env.clock.set(_NOW + dt.timedelta(minutes=1))
    await env.runner.tick()  # unknown again
    control_plane._timing_out.clear()
    control_plane._outcomes["command"] = CommandOutcome(status=CommandStatus.INTERNAL)
    env.clock.set(_NOW + dt.timedelta(minutes=2))
    await env.runner.tick()  # failure: an escalation
    env.clock.set(_NOW + dt.timedelta(minutes=3))
    await env.runner.tick()  # failure again
    control_plane._outcomes["command"] = CommandOutcome(status=CommandStatus.OK)
    env.clock.set(_NOW + dt.timedelta(minutes=4))
    await env.runner.tick()  # success
    control_plane._outcomes["command"] = CommandOutcome(status=CommandStatus.INTERNAL)
    env.clock.set(_NOW + dt.timedelta(minutes=5))
    await env.runner.tick()  # failure: a new incident

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.UNKNOWN,
        ScheduleRunOutcome.UNKNOWN,
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
        ScheduleRunOutcome.FAILURE,
    ]
    assert _notices(env) == [_UNKNOWN, _FAILED, _RECOVERED, _FAILED]


async def test_an_unknown_outcome_after_a_failure_stays_silent() -> None:
    # "May have run" after "failed" is no escalation, and the failure that follows
    # is the same incident's: one toast until the schedule recovers.
    control_plane = _TimesOut()
    control_plane._outcomes["command"] = CommandOutcome(status=CommandStatus.INTERNAL)
    env = _env(control_plane=control_plane)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(60),
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # failure
    control_plane._timing_out.add("command")
    env.clock.set(_NOW + dt.timedelta(minutes=1))
    await env.runner.tick()  # unknown
    control_plane._timing_out.clear()
    env.clock.set(_NOW + dt.timedelta(minutes=2))
    await env.runner.tick()  # failure

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.UNKNOWN,
        ScheduleRunOutcome.FAILURE,
    ]
    assert _notices(env) == [_FAILED]


async def test_the_notification_frames_carry_the_action_and_the_outcome() -> None:
    # The frame says what ran and how it ended, not an English title, so the WebUI words
    # it in the viewer's language. Through the real adapter onto the bus: an unknown
    # then a failure notify twice, and the success recovers.
    bus = InProcessRealTimeEvents()
    firehose = bus.subscribe_all(streams=frozenset({EventStream.NOTIFICATION}))
    control_plane = _TimesOut("command")
    env = _env(control_plane=control_plane)
    runner = replace(env.runner, notifier=RealTimeEventsNotifier(bus))
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(60),
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await runner.tick()  # unknown
    control_plane._timing_out.clear()
    control_plane._outcomes["command"] = CommandOutcome(status=CommandStatus.INTERNAL)
    env.clock.set(_NOW + dt.timedelta(minutes=1))
    await runner.tick()  # failure
    control_plane._outcomes["command"] = CommandOutcome(status=CommandStatus.OK)
    env.clock.set(_NOW + dt.timedelta(minutes=2))
    await runner.tick()  # success

    frames = [await asyncio.wait_for(anext(firehose), timeout=1) for _ in range(3)]
    await firehose.aclose()
    sid = str(server.id.value)
    assert [(frame.server_id, frame.payload) for frame in frames] == [
        (
            sid,
            {
                "kind": "schedule_failed",
                "action": "command",
                "outcome": "unknown",
                "detail": "worker timed out",
            },
        ),
        (
            sid,
            {
                "kind": "schedule_failed",
                "action": "command",
                "outcome": "failure",
                "detail": "dispatch failed",
            },
        ),
        (sid, {"kind": "schedule_recovered", "action": "command", "detail": ""}),
    ]


async def test_a_failing_schedule_stays_silent_across_ticks_it_is_not_due() -> None:
    # The incident lasts until a success, not until the next tick: a failing
    # schedule that is not due on a tick is still failing, and its next failure
    # is the same incident's.
    refuse = FakeControlPlane(
        outcomes={"command": CommandOutcome(status=CommandStatus.INTERNAL)}
    )
    env = _env(control_plane=refuse)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # failure
    later = _NOW + dt.timedelta(minutes=30)
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], later
    )
    env.clock.set(_NOW + dt.timedelta(minutes=1))
    await env.runner.tick()  # not due
    env.clock.set(later)
    await env.runner.tick()  # failure again

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.FAILURE,
    ]
    assert _notices(env) == [_FAILED]


async def test_a_schedule_deleted_between_ticks_leaves_no_toast_state() -> None:
    # A schedule deleted while it was failing never reaches the claim or the
    # record that would forget it; the next tick drops its toast state, or the
    # entry would stay until the API restarts.
    refuse = FakeControlPlane(
        outcomes={"command": CommandOutcome(status=CommandStatus.INTERNAL)}
    )
    env = _env(control_plane=refuse)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # failure
    assert schedule.id in env.runner._notifying

    await env.uow.schedules.delete(schedule.id)
    env.clock.set(_NOW + dt.timedelta(minutes=1))
    await env.runner.tick()

    assert schedule.id not in env.runner._notifying


async def test_a_deleted_schedules_pending_retry_still_logs_the_delete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Pruning the toast state leaves a pending backup retry alone: the retry still
    # reaches its claim, which logs the delete once and dispatches nothing, as
    # ``tests/integration/test_schedule_runner_delete_races.py`` pins against Postgres.
    caplog.set_level(logging.INFO)
    env = _env(control_plane=FakeControlPlane(unavailable_kinds={"snapshot"}))
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    await env.runner.tick()  # failure: arms the retry and the toast state
    dispatched = list(env.control_plane.dispatched)
    await env.uow.schedules.delete(schedule.id)
    caplog.clear()

    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert env.control_plane.dispatched == dispatched
    assert [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
        and str(schedule.id.value) in record.getMessage()
    ] == [
        f"schedule {schedule.id.value} was deleted before its backup retry; "
        "not dispatched"
    ]


class _UnknownExecute(ExecuteScheduleAction):
    """Executor whose every action ends with an unknown outcome."""

    async def __call__(
        self,
        *,
        server_id: ServerId,
        action: ScheduleAction,
        command: str | None,
        only_when_running: bool | None,
    ) -> ActionResult:
        return ActionResult(ScheduleRunOutcome.UNKNOWN, "worker timed out", None)


async def test_an_unknown_backup_outcome_arms_no_retry() -> None:
    # An action that may still have run is never retried: a retry could repeat it.
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=True,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    base_factory = env.runner.make_execute

    def _make_unknown() -> ExecuteScheduleAction:
        base = base_factory()
        return _UnknownExecute(
            uow=base.uow,
            send_command=base.send_command,
            start_server=base.start_server,
            stop_server=base.stop_server,
            restart_server=base.restart_server,
            create_backup=base.create_backup,
        )

    env.runner.make_execute = _make_unknown

    await env.runner.tick()
    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.UNKNOWN]


async def test_run_history_is_capped() -> None:
    env = _env(history_cap=2)
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    for i in range(1, 4):  # three due occurrences, spaced past the interval
        env.clock.set(_NOW + dt.timedelta(seconds=i * (_HOUR + 100)))
        stored = env.uow.schedules.by_id[schedule.id]
        env.uow.schedules.by_id[schedule.id] = _replace_next_run(
            stored, env.clock.now() - dt.timedelta(seconds=10)
        )
        await env.runner.tick()

    assert len(_runs(env, schedule)) == 2


class _BoomExecute(ExecuteScheduleAction):
    """Executor that blows up for STOP actions, to test tick isolation."""

    async def __call__(
        self,
        *,
        server_id: ServerId,
        action: ScheduleAction,
        command: str | None,
        only_when_running: bool | None,
    ) -> ActionResult | Deferred:
        if action is ScheduleAction.STOP:
            raise RuntimeError("boom")
        return await super().__call__(
            server_id=server_id,
            action=action,
            command=command,
            only_when_running=only_when_running,
        )


async def test_one_schedule_exception_does_not_stop_the_tick() -> None:
    env = _env()
    base_factory = env.runner.make_execute

    def _make_boom() -> ExecuteScheduleAction:
        base = base_factory()
        return _BoomExecute(
            uow=base.uow,
            send_command=base.send_command,
            start_server=base.start_server,
            stop_server=base.stop_server,
            restart_server=base.restart_server,
            create_backup=base.create_backup,
        )

    env.runner.make_execute = _make_boom
    running = _running_server()
    boom = _schedule(
        running,
        action=ScheduleAction.STOP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    ok = _schedule(
        running,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(running)
    env.uow.schedules.seed(boom)
    env.uow.schedules.seed(ok)

    await env.runner.tick()  # must not raise

    assert _runs(env, ok) == [ScheduleRunOutcome.SUCCESS]
    advanced = env.uow.schedules.by_id[ok.id].next_run_at
    assert advanced is not None and advanced > _NOW


def _warned_lines(env: _Env) -> list[str]:
    return [line for _server_id, line in env.control_plane.commands]


async def _cadence(env: _Env) -> None:
    """One cadence of the schedule loop: the tick, and the warning pass that runs
    beside it."""

    await env.runner.tick()
    await env.runner.send_warnings()


async def test_due_warning_broadcasts_say_message_without_a_run_row() -> None:
    env = _env()
    server = _running_server()
    occurrence = _NOW + dt.timedelta(minutes=5)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(WarningStep(offset_minutes=5, message="stopping in 5"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # now == occurrence - 5min: the 5-minute warn is due

    # A warning is best-effort: no run row, no audit, no notification, and the
    # occurrence itself has not fired.
    assert _warned_lines(env) == ["say stopping in 5"]
    assert _runs(env, schedule) == []
    assert env.audit.events == []
    assert env.notifier.notifications == []
    assert env.uow.schedules.by_id[schedule.id].next_run_at == occurrence


async def test_each_warning_step_broadcasts_once_at_its_offset() -> None:
    env = _env()
    server = _running_server()
    occurrence = _NOW + dt.timedelta(minutes=10)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(
            WarningStep(offset_minutes=10, message="10"),
            WarningStep(offset_minutes=5, message="5"),
            WarningStep(offset_minutes=1, message="1"),
        ),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # T-10
    env.clock.set(occurrence - dt.timedelta(minutes=5))
    await _cadence(env)  # T-5
    env.clock.set(occurrence - dt.timedelta(minutes=1))
    await _cadence(env)  # T-1

    assert _warned_lines(env) == ["say 10", "say 5", "say 1"]
    assert _runs(env, schedule) == []


async def test_warning_not_rebroadcast_on_a_later_tick() -> None:
    env = _env()
    server = _running_server()
    occurrence = _NOW + dt.timedelta(minutes=5)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(WarningStep(offset_minutes=5, message="soon"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # T-5: broadcast once
    env.clock.set(occurrence - dt.timedelta(minutes=4))
    await _cadence(env)  # still within grace, but already sent

    assert _warned_lines(env) == ["say soon"]


async def test_a_stored_command_past_the_console_limit_fails_its_run() -> None:
    # A stored command over the console-line bound is not migrated: its occurrence fails
    # with a reason that names the cause, and nothing is sent.
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say " + "a" * MAX_CONSOLE_LINE_BYTES,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert _run_details(env, schedule) == ["console_line_too_long"]


async def test_a_stored_warning_past_the_console_limit_is_skipped() -> None:
    # The same for a warning step's message: its broadcast is skipped, the step
    # beside it and the occurrence it heralds are unaffected.
    env = _env()
    server = _running_server()
    occurrence = _NOW + dt.timedelta(minutes=5)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(
            WarningStep(offset_minutes=5, message="a" * MAX_CONSOLE_LINE_BYTES),
            WarningStep(offset_minutes=1, message="1"),
        ),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # T-5: over the limit, skipped
    env.clock.set(occurrence - dt.timedelta(minutes=1))
    await _cadence(env)  # T-1
    env.clock.set(occurrence)
    await _cadence(env)  # T: the stop occurrence fires

    assert _warned_lines(env) == ["say 1"]
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]


async def test_warnings_broadcast_then_the_occurrence_stops_the_server() -> None:
    env = _env()
    server = _running_server()
    occurrence = _NOW + dt.timedelta(minutes=5)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(
            WarningStep(offset_minutes=5, message="5"),
            WarningStep(offset_minutes=1, message="1"),
        ),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # T-5
    env.clock.set(occurrence - dt.timedelta(minutes=1))
    await _cadence(env)  # T-1
    env.clock.set(occurrence)
    await _cadence(env)  # T: the stop occurrence fires

    assert _warned_lines(env) == ["say 5", "say 1"]
    assert [k for k, *_ in env.control_plane.dispatched].count("stop") == 1
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]


async def test_warning_skipped_when_server_offline_does_not_affect_the_run() -> None:
    env = _env()
    server = _stopped_server()
    occurrence = _NOW + dt.timedelta(minutes=5)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(WarningStep(offset_minutes=5, message="soon"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # server offline at warn time

    assert _warned_lines(env) == []
    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == []
    assert env.notifier.notifications == []
    assert env.uow.schedules.by_id[schedule.id].next_run_at == occurrence


async def test_a_warning_due_mid_restart_goes_out_once_the_server_runs_again() -> None:
    # Another schedule's restart of the same server is in flight when the warn
    # instant arrives: the step stays pending through each state the Worker
    # reports for the restart, and goes out once the server runs again, within
    # the grace.
    env = _env()
    server = _running_server()
    occurrence = _NOW + dt.timedelta(minutes=5)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(WarningStep(offset_minutes=5, message="stop in 5 min"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    row = env.uow.servers.by_id[server.id]

    for seconds, state in (
        (0, ObservedState.STOPPING),
        (15, ObservedState.STOPPED),
        (30, ObservedState.STARTING),
    ):
        row.observed_state = state
        env.clock.set(_NOW + dt.timedelta(seconds=seconds))
        await env.runner.send_warnings()
    assert _warned_lines(env) == []

    row.observed_state = ObservedState.RUNNING
    env.clock.set(_NOW + dt.timedelta(seconds=45))
    await env.runner.send_warnings()

    assert _warned_lines(env) == ["say stop in 5 min"]


async def test_warning_dispatch_failure_is_swallowed() -> None:
    refuse = FakeControlPlane(
        outcomes={"command": CommandOutcome(status=CommandStatus.INTERNAL)}
    )
    env = _env(control_plane=refuse)
    server = _running_server()
    occurrence = _NOW + dt.timedelta(minutes=5)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(WarningStep(offset_minutes=5, message="soon"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # the warn dispatch is refused by the worker

    # A send failure is logged and skipped, and the occurrence is untouched.
    assert _runs(env, schedule) == []
    assert env.notifier.notifications == []
    assert env.uow.schedules.by_id[schedule.id].next_run_at == occurrence


async def test_schedule_enabled_inside_window_sends_only_steps_still_ahead() -> None:
    env = _env()
    server = _running_server()
    # First seen ~3 minutes before T: the 5-minute warn instant is already two
    # minutes past (dropped), the 1-minute warn is still two minutes ahead (fires).
    occurrence = _NOW + dt.timedelta(minutes=3)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(
            WarningStep(offset_minutes=5, message="5"),
            WarningStep(offset_minutes=1, message="1"),
        ),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # T-3: the 5-minute warn is stale, the 1-minute not yet due
    assert _warned_lines(env) == []

    env.clock.set(occurrence - dt.timedelta(minutes=1))
    await _cadence(env)  # T-1: only the 1-minute warning
    assert _warned_lines(env) == ["say 1"]


async def test_no_warning_for_a_past_due_occurrence() -> None:
    env = _env()
    server = _running_server()
    # The occurrence is already due — handled by the due poll, not the look-ahead —
    # so its warnings are in the past and must not fire late.
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
        warning_steps=(WarningStep(offset_minutes=5, message="5"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)

    assert _warned_lines(env) == []


def _missed_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "missed its send window" in r.message]


async def test_warning_window_between_coarse_ticks_is_logged_not_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A 120 s tick (effective grace 120 s) and a 1-minute warning whose whole send
    # window [T-60, T) falls between two ticks. The step cannot broadcast, but it must
    # be logged once at warning level, and the stop at T must be unaffected.
    env = _env(warning_grace=dt.timedelta(seconds=120))
    server = _running_server()
    occurrence = _NOW + dt.timedelta(seconds=120)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(WarningStep(offset_minutes=1, message="soon"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # T-120: the warn instant (T-60) has not arrived
    env.clock.set(occurrence)
    await _cadence(env)  # T: the occurrence fires; the window was skipped

    assert _warned_lines(env) == []
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    missed = _missed_logs(caplog)
    assert len(missed) == 1
    assert missed[0].levelno == logging.WARNING
    assert str(schedule.id.value) in missed[0].getMessage()
    assert "1-minute" in missed[0].getMessage()


async def test_warning_offset_above_coarse_tick_fires_late_but_before_t() -> None:
    # With the effective grace matching a coarse tick, a warn instant that fell
    # between ticks still broadcasts on the next tick — late, but strictly
    # before the occurrence.
    env = _env(warning_grace=dt.timedelta(seconds=120))
    server = _running_server()
    occurrence = _NOW + dt.timedelta(seconds=200)
    # 5-minute warning: its warn instant (T-300) is 100 s past at this tick —
    # beyond the 60 s floor, within the derived 120 s grace.
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(WarningStep(offset_minutes=5, message="soon"),),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)

    assert _warned_lines(env) == ["say soon"]
    # Only the warning broadcast — the stop itself has not fired yet.
    assert [k for k, *_ in env.control_plane.dispatched] == ["command"]
    assert _runs(env, schedule) == []


async def test_stale_step_of_late_enabled_schedule_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    env = _env()
    server = _running_server()
    # First seen 3 minutes before T: the 5-minute step's window ended at T-4.
    occurrence = _NOW + dt.timedelta(minutes=3)
    schedule = _schedule(
        server,
        action=ScheduleAction.STOP,
        next_run_at=occurrence,
        warning_steps=(
            WarningStep(offset_minutes=5, message="5"),
            WarningStep(offset_minutes=1, message="1"),
        ),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await _cadence(env)  # T-3: the 5-minute step is already unsendable
    env.clock.set(occurrence - dt.timedelta(minutes=2))
    await _cadence(env)  # T-2: consumed — must not log again

    assert _warned_lines(env) == []
    missed = _missed_logs(caplog)
    assert len(missed) == 1
    assert "5-minute" in missed[0].getMessage()

    env.clock.set(occurrence - dt.timedelta(minutes=1))
    await _cadence(env)  # T-1: the still-ahead step fires normally

    assert _warned_lines(env) == ["say 1"]
    assert len(_missed_logs(caplog)) == 1


async def test_sent_state_prunes_entries_for_past_occurrences() -> None:
    env = _env()
    schedule_id = ScheduleId.new()
    past = (schedule_id, _NOW - dt.timedelta(minutes=1), 5)
    future = (schedule_id, _NOW + dt.timedelta(minutes=10), 5)
    env.runner._warned = {past, future}

    await env.runner.tick()

    # Dropped each tick so the in-memory sent-state stays bounded.
    assert env.runner._warned == {future}


def _replace_next_run(schedule: Schedule, next_run_at: dt.datetime) -> Schedule:
    return replace(schedule, next_run_at=next_run_at)


def _scheduled_backup(env: _Env, server: Server, created_at: dt.datetime) -> Backup:
    backup = Backup(
        id=BackupId.new(),
        server_id=server.id,
        storage_ref=f"ref-{uuid.uuid4().hex}",
        size_bytes=1,
        source=BackupSource.SCHEDULED,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=created_at,
    )
    env.uow.backups.seed(backup)
    return backup


def _scheduled_rows(env: _Env, server: Server) -> list[Backup]:
    return [
        b
        for b in env.uow.backups.by_id.values()
        if b.server_id == server.id and b.source is BackupSource.SCHEDULED
    ]


async def test_successful_backup_run_prunes_per_retention_policy() -> None:
    # With keep-1 configured, the backup the due occurrence just created is kept and the
    # older scheduled backup is pruned, while a manual backup survives.
    env = _env()
    server = _stopped_server()
    server.backup_retention = {"keep_last": 1}
    env.uow.servers.seed(server)
    old = _scheduled_backup(env, server, _NOW - dt.timedelta(days=1))
    manual = Backup(
        id=BackupId.new(),
        server_id=server.id,
        storage_ref="manual-ref",
        size_bytes=1,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=uuid.uuid4(),
        created_at=_NOW - dt.timedelta(days=30),
    )
    env.uow.backups.seed(manual)
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    remaining = _scheduled_rows(env, server)
    assert len(remaining) == 1
    assert remaining[0].id != old.id  # the fresh backup survived, the old went
    assert manual.id in env.uow.backups.by_id
    # No notification for the prune: only run failures notify.
    assert env.notifier.notifications == []


async def test_prune_failure_does_not_fail_the_successful_backup_run() -> None:
    class _FailingDeleteStore(FakeBackupArchiveStore):
        async def delete(
            self,
            *,
            community_id: CommunityId,
            server_id: ServerId,
            storage_ref: str,
        ) -> None:
            raise RuntimeError("storage down")

    env = _env(backup_store=_FailingDeleteStore())
    server = _stopped_server()
    server.backup_retention = {"keep_last": 1}
    env.uow.servers.seed(server)
    _scheduled_backup(env, server, _NOW - dt.timedelta(days=1))
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    # The run stays a recorded SUCCESS and nothing is notified: the prune failure is
    # isolated.
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]
    assert env.notifier.notifications == []
    # Nothing was pruned (the archive delete failed before the row delete).
    assert len(_scheduled_rows(env, server)) == 2


async def test_skipped_backup_run_does_not_prune() -> None:
    env = _env()
    server = _server(
        desired=DesiredState.RUNNING, observed=ObservedState.STARTING, worker=_WORKER
    )
    server.backup_retention = {"keep_last": 1}
    env.uow.servers.seed(server)
    old = _scheduled_backup(env, server, _NOW - dt.timedelta(days=1))
    extra = _scheduled_backup(env, server, _NOW - dt.timedelta(days=2))
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.SKIPPED]
    assert {old.id, extra.id} <= set(env.uow.backups.by_id)


async def test_failed_backup_run_does_not_prune() -> None:
    # A scheduled backup rolls off only when a new backup succeeds. A failed run must
    # not invoke retention: it would delete recovery points while backups are failing.
    env = _env(backup_store=_DiskFullBackupStore())
    server = _stopped_server()
    server.backup_retention = {"keep_last": 1}
    env.uow.servers.seed(server)
    old = _scheduled_backup(env, server, _NOW - dt.timedelta(days=1))
    extra = _scheduled_backup(env, server, _NOW - dt.timedelta(days=2))
    spy = _SpyPrune(
        uow=env.uow,
        backup_store=FakeBackupArchiveStore(),
        audit=env.audit,
    )
    env.runner.make_prune = lambda: spy
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert _runs(env, schedule) == [ScheduleRunOutcome.FAILURE]
    assert spy.calls == []
    assert {old.id, extra.id} <= set(env.uow.backups.by_id)


async def test_successful_backup_retry_also_prunes() -> None:
    store = FakeBackupArchiveStore(missing=True)
    env = _env(backup_store=store)
    server = _stopped_server()
    server.backup_retention = {"keep_last": 1}
    env.uow.servers.seed(server)
    old = _scheduled_backup(env, server, _NOW - dt.timedelta(days=1))
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.schedules.seed(schedule)

    await env.runner.tick()  # fails, arms the one-shot retry; nothing pruned
    assert old.id in env.uow.backups.by_id
    store._missing = False  # the retry will now succeed
    # Isolate the retry from the interval grid (see the retry tests above).
    env.uow.schedules.by_id[schedule.id] = _replace_next_run(
        env.uow.schedules.by_id[schedule.id], _NOW + dt.timedelta(days=1)
    )

    env.clock.set(_NOW + dt.timedelta(minutes=30))
    await env.runner.tick()

    assert _runs(env, schedule) == [
        ScheduleRunOutcome.FAILURE,
        ScheduleRunOutcome.SUCCESS,
    ]
    remaining = _scheduled_rows(env, server)
    assert len(remaining) == 1
    assert remaining[0].id != old.id


def test_safe_hydrate_skips_unloadable_rows_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A ScheduleModel with invalid cadence data is skipped, not propagated.

    A corrupted row (e.g. interval_seconds below the domain floor from a manual DB edit)
    must not prevent the remaining valid rows from loading.
    """

    from mc_server_dashboard_api.servers.adapters.schedule_models import ScheduleModel
    from mc_server_dashboard_api.servers.adapters.schedule_repository import (
        _safe_hydrate,
    )

    good_id = uuid.uuid4()
    bad_id = uuid.uuid4()
    server_id = uuid.uuid4()

    good_row = ScheduleModel(
        id=good_id,
        server_id=server_id,
        name="nightly-backup",
        action="backup",
        payload={},
        cron=None,
        interval_seconds=3600,
        timezone="UTC",
        enabled=True,
        next_run_at=_NOW,
        last_run_at=None,
        created_by=None,
        created_at=_NOW,
        updated_at=_NOW,
    )
    bad_row = ScheduleModel(
        id=bad_id,
        server_id=server_id,
        name="corrupted",
        action="backup",
        payload={},
        cron=None,
        interval_seconds=0,  # below the MIN_INTERVAL_SECONDS floor
        timezone="UTC",
        enabled=True,
        next_run_at=_NOW,
        last_run_at=None,
        created_by=None,
        created_at=_NOW,
        updated_at=_NOW,
    )

    with caplog.at_level(logging.WARNING):
        result, failed_ids = _safe_hydrate([bad_row, good_row])

    # The bad row is reported for quarantine.
    assert len(result) == 1
    assert result[0].id.value == good_id
    assert failed_ids == [bad_id]

    hydration_warnings = [r for r in caplog.records if "failed to hydrate" in r.message]
    assert len(hydration_warnings) == 1
    assert str(bad_id) in hydration_warnings[0].getMessage()


async def test_tick_commits_its_poll_transactions() -> None:
    """The due poll and the warning poll each commit their transaction.

    A corrupt row is quarantined (``enabled = false``) by a staged UPDATE inside
    ``list_due`` / ``list_warning_candidates``; the runner must commit the poll's
    unit of work or the quarantine would roll back and respool every tick. With
    no schedules seeded both polls are empty, so the only commits are the two
    poll-transaction commits.
    """

    env = _env()
    await _cadence(env)
    assert env.uow.commits == 2


async def test_advance_does_not_clobber_a_concurrently_edited_cadence() -> None:
    """A concurrent PATCH that recomputed next_run_at wins."""
    original_next = _NOW - dt.timedelta(seconds=10)
    patched_next = _NOW + dt.timedelta(hours=5)

    class _RacingControlPlane(FakeControlPlane):
        def __init__(self, uow: FakeUnitOfWork, schedule_id: ScheduleId) -> None:
            super().__init__()
            self._uow = uow
            self._schedule_id = schedule_id

        async def command(
            self, *, worker_id: WorkerId, server_id: ServerId, line: str
        ) -> CommandOutcome:
            # The PATCH lands between list_due and _advance.
            stored = self._uow.schedules.by_id[self._schedule_id]
            self._uow.schedules.by_id[self._schedule_id] = replace(
                stored, next_run_at=patched_next
            )
            return await super().command(
                worker_id=worker_id, server_id=server_id, line=line
            )

    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(_HOUR),
        next_run_at=original_next,
    )

    cp = _RacingControlPlane(FakeUnitOfWork(), schedule.id)
    env = _env(control_plane=cp)
    cp._uow = env.uow
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)

    await env.runner.tick()

    assert [k for k, *_ in env.control_plane.dispatched] == ["command"]
    # The advance was a no-op: its CAS on fired_occurrence failed.
    final = env.uow.schedules.by_id[schedule.id]
    assert final.next_run_at == patched_next


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param({"enabled": False, "next_run_at": None}, id="disabled"),
        pytest.param({"next_run_at": _NOW + dt.timedelta(hours=5)}, id="rescheduled"),
    ],
)
async def test_schedule_edited_after_the_poll_is_not_dispatched(
    edit: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    poll = env.uow.schedules.list_due

    async def list_then_edit(now: dt.datetime) -> list[Schedule]:
        due = await poll(now)
        stored = env.uow.schedules.by_id[schedule.id]
        env.uow.schedules.by_id[schedule.id] = replace(stored, **edit)  # type: ignore[arg-type]
        return due

    env.uow.schedules.list_due = list_then_edit  # type: ignore[method-assign]

    with caplog.at_level(logging.INFO):
        await env.runner.tick()

    # The occurrence the poll read no longer exists: nothing ran or was recorded.
    assert env.control_plane.dispatched == []
    assert _runs(env, schedule) == []
    assert [r.levelno for r in caplog.records if "not dispatched" in r.message] == [
        logging.INFO
    ]


async def test_a_command_edited_after_the_poll_runs_as_edited() -> None:
    env = _env()
    server = _running_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say old",
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    poll = env.uow.schedules.list_due

    async def list_then_edit(now: dt.datetime) -> list[Schedule]:
        due = await poll(now)
        stored = env.uow.schedules.by_id[schedule.id]
        env.uow.schedules.by_id[schedule.id] = replace(stored, command="say new")
        return due

    env.uow.schedules.list_due = list_then_edit  # type: ignore[method-assign]

    await env.runner.tick()

    assert [line for _server_id, line in env.control_plane.commands] == ["say new"]
    assert _runs(env, schedule) == [ScheduleRunOutcome.SUCCESS]


# The lifespan shutdown stops the schedule loop taking ticks and gives the runs
# in flight up to the drain to finish. A backup that finishes in time is
# recorded as usual. One the drain cancels leaves no row at any point, since its
# archive is written before its row, and CreateBackup deletes an
# archive it wrote while its row's COMMIT is unsent.

# Far longer than any test here takes, so a drain of it never runs out.
_LONG_DRAIN = 3600.0


class _HangingArchiveStore(FakeBackupArchiveStore):
    """Waits for ``release`` at ``point``: before its archive write, or after it,
    reading the size."""

    def __init__(self, point: str) -> None:
        super().__init__()
        self._point = point
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        # The servers whose call is waiting at the point.
        self.hanging: set[ServerId] = set()

    async def _hang(self, point: str, server_id: ServerId) -> None:
        if point == self._point:
            self.entered.set()
            self.hanging.add(server_id)
            await self.release.wait()
            self.hanging.discard(server_id)

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        await self._hang("write", server_id)
        await super().create_from_current(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )

    async def size(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        await self._hang("size", server_id)
        return await super().size(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


class _HangingInsert(FakeBackupRepository):
    """The row's INSERT is sent and never answered, so its COMMIT is never sent."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()

    async def add(self, backup: Backup) -> None:
        self.entered.set()
        await asyncio.Event().wait()


@dataclass
class _HangingBackup:
    env: _Env
    store: FakeBackupArchiveStore
    schedule: Schedule
    entered: asyncio.Event


def _backup_hanging_at(point: str) -> _HangingBackup:
    if point == "insert":
        backups = _HangingInsert()
        store = FakeBackupArchiveStore()
        env = _env(backup_store=store, uow=FakeUnitOfWork(backups=backups))
        entered = backups.entered
    else:
        store = _HangingArchiveStore(point)
        env = _env(backup_store=store)
        entered = store.entered
    server = _stopped_server()
    schedule = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    env.uow.servers.seed(server)
    env.uow.schedules.seed(schedule)
    return _HangingBackup(env, store, schedule, entered)


@dataclass
class _YieldingRunner:
    """The real runner, yielding to the event loop once per tick.

    With the fakes, a tick that finds nothing due awaits nothing that suspends,
    so a loop that kept ticking after its stop would never let the tests' own
    timeouts fire.
    """

    runner: RunScheduleTick

    async def tick(self) -> None:
        await asyncio.sleep(0)
        # The loop's own tick, which does not wait for the runs it starts.
        await RunScheduleTick.tick(self.runner)

    async def send_warnings(self) -> None:
        await asyncio.sleep(0)
        await self.runner.send_warnings()

    async def wait_for_runs(self) -> None:
        await self.runner.wait_for_runs()

    async def cancel_runs(self) -> None:
        await self.runner.cancel_runs()


def _start_loop(env: _Env) -> tuple[asyncio.Task[None], asyncio.Event]:
    stopping = asyncio.Event()
    loop = asyncio.create_task(
        run_schedule_loop(
            cast(RunScheduleTick, _YieldingRunner(env.runner)),
            tick_seconds=0.01,
            stopping=stopping,
        )
    )
    return loop, stopping


async def test_a_shutdown_during_a_backup_the_drain_outlasts_records_it() -> None:
    backup = _backup_hanging_at("write")
    assert isinstance(backup.store, _HangingArchiveStore)
    loop, stopping = _start_loop(backup.env)
    await asyncio.wait_for(backup.entered.wait(), 5)

    shutdown = asyncio.create_task(
        drain_schedule_loop(loop, stopping, drain_seconds=_LONG_DRAIN)
    )
    await asyncio.sleep(0.05)
    backup.store.release.set()
    async with asyncio.timeout(5):
        await shutdown

    (row,) = backup.env.uow.backups.by_id.values()
    assert backup.store.archives == {row.storage_ref}
    assert _runs(backup.env, backup.schedule) == [ScheduleRunOutcome.SUCCESS]


@pytest.mark.parametrize("point", ["write", "size", "insert"])
async def test_a_shutdown_whose_drain_runs_out_mid_backup_leaves_no_row_or_archive(
    point: str,
) -> None:
    backup = _backup_hanging_at(point)
    loop, stopping = _start_loop(backup.env)
    await asyncio.wait_for(backup.entered.wait(), 5)

    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=0.01)

    assert loop.cancelled()
    assert backup.env.uow.backups.by_id == {}
    assert backup.store.archives == set()
    assert _runs(backup.env, backup.schedule) == []


# A backup can take minutes. Server A's backup hangs in its archive write while
# server B's restart warns 5 minutes ahead: the warning neither waits for the
# backup nor loses its send window to it.


class _SayingControlPlane(FakeControlPlane):
    """Notes the fake clock's time of each ``say``, and signals the first."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self._clock = clock
        self.said_at: list[dt.datetime] = []
        self.said = asyncio.Event()

    async def command(
        self, *, worker_id: WorkerId, server_id: ServerId, line: str
    ) -> CommandOutcome:
        self.said_at.append(self._clock.now())
        self.said.set()
        return await super().command(
            worker_id=worker_id, server_id=server_id, line=line
        )


@dataclass
class _LongTick:
    env: _Env
    store: _HangingArchiveStore
    control_plane: _SayingControlPlane
    backup: Schedule
    restart: Schedule


def _long_tick_beside_a_restart(restart_at: dt.datetime) -> _LongTick:
    clock = FakeClock(_NOW)
    store = _HangingArchiveStore("write")
    control_plane = _SayingControlPlane(clock)
    env = _env(clock=clock, backup_store=store, control_plane=control_plane)
    a = _stopped_server()
    b = _running_server()
    backup = _schedule(
        a,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    restart = _schedule(
        b,
        action=ScheduleAction.RESTART,
        next_run_at=restart_at,
        warning_steps=(WarningStep(offset_minutes=5, message="restart in 5 min"),),
    )
    for server in (a, b):
        env.uow.servers.seed(server)
    for schedule in (backup, restart):
        env.uow.schedules.seed(schedule)
    return _LongTick(env, store, control_plane, backup, restart)


async def test_a_warning_due_as_a_long_tick_begins_goes_out_during_it() -> None:
    restart_at = _NOW + dt.timedelta(minutes=5)
    run = _long_tick_beside_a_restart(restart_at)
    loop, stopping = _start_loop(run.env)
    await asyncio.wait_for(run.store.entered.wait(), 5)

    # The backup still hangs: the warning does not wait for it.
    await asyncio.wait_for(run.control_plane.said.wait(), 5)

    assert _warned_lines(run.env) == ["say restart in 5 min"]
    assert run.control_plane.said_at == [_NOW]
    assert _runs(run.env, run.backup) == []
    run.store.release.set()
    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=_LONG_DRAIN)


async def test_a_warning_that_comes_due_during_a_long_tick_is_not_missed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    restart_at = _NOW + dt.timedelta(minutes=7)
    run = _long_tick_beside_a_restart(restart_at)
    loop, stopping = _start_loop(run.env)
    await asyncio.wait_for(run.store.entered.wait(), 5)

    # The warn instant arrives two minutes into the backup.
    run.env.clock.set(_NOW + dt.timedelta(minutes=2))
    await asyncio.wait_for(run.control_plane.said.wait(), 5)
    assert run.control_plane.said_at == [_NOW + dt.timedelta(minutes=2)]

    # The backup ends six minutes in. The tick after it, and the restart's own,
    # neither send the warning again nor log it missed.
    run.env.clock.set(_NOW + dt.timedelta(minutes=6))
    run.store.release.set()
    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=_LONG_DRAIN)
    run.env.clock.set(_NOW + dt.timedelta(minutes=6, seconds=20))
    await _cadence(run.env)
    run.env.clock.set(restart_at)
    await _cadence(run.env)

    assert _warned_lines(run.env) == ["say restart in 5 min"]
    assert _runs(run.env, run.backup) == [ScheduleRunOutcome.SUCCESS]
    assert _runs(run.env, run.restart) == [ScheduleRunOutcome.SUCCESS]
    assert _missed_logs(caplog) == []


# The tick does not wait for the runs it starts: each server's due schedules run
# in a task of that server's own, so a run held for minutes holds only the
# later schedules of its own server.


async def _until(predicate: Callable[[], bool], *, bound: float = 5.0) -> None:
    """Wait for ``predicate``, at most ``bound`` real seconds.

    Returns either way, so the assertion after it says what is missing.
    """

    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(bound):
            while not predicate():
                await asyncio.sleep(0.01)


def _started_at(env: _Env, schedule: Schedule) -> list[dt.datetime]:
    return [
        run.started_at
        for run in env.uow.schedule_runs.rows
        if run.schedule_id == schedule.id
    ]


class _FailsOnceThenHangs(_HangingArchiveStore):
    """Its first archive write fails, as on a full disk; the next ones wait."""

    def __init__(self) -> None:
        super().__init__("write")
        self._failed = False

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        if not self._failed:
            self._failed = True
            raise OSError("disk full")
        await super().create_from_current(
            community_id=community_id, server_id=server_id, storage_ref=storage_ref
        )


@dataclass(frozen=True)
class _HangingPrune(PruneScheduledBackups):
    """Waits for ``release`` once called for server ``held``, as a prune whose store
    stalls. Prunes any other server as usual."""

    held: ServerId | None = None
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[Backup]:
        if server_id != self.held:
            return await super().__call__(
                community_id=community_id, server_id=server_id
            )
        self.entered.set()
        await self.release.wait()
        return []


@pytest.mark.parametrize("held", ["occurrence", "retry", "prune"])
async def test_other_servers_schedules_start_on_time_while_one_servers_run_is_held(
    held: str,
) -> None:
    clock = FakeClock(_NOW)
    hanging = (
        _FailsOnceThenHangs() if held == "retry" else _HangingArchiveStore("write")
    )
    store = FakeBackupArchiveStore() if held == "prune" else hanging
    env = _env(
        clock=clock,
        backup_store=store,
        control_plane=FakeControlPlane(place_to=_WORKER),
    )
    a = _stopped_server()
    b1 = _running_server()
    b2 = _stopped_server()
    # Where A's run is held: in its archive write, in the archive write of the retry
    # of an occurrence that failed, or in the retention prune after its backup.
    hold: _HangingArchiveStore | _HangingPrune = hanging
    if held == "prune":
        hold = _HangingPrune(
            uow=FakeUnitOfWork(servers=env.uow.servers, backups=env.uow.backups),
            backup_store=store,
            audit=env.audit,
            held=a.id,
        )
        env.runner.make_prune = lambda: hold
    backup = _schedule(
        a,
        action=ScheduleAction.BACKUP,
        cadence=_HOURLY,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    # When A's run begins to be held: its occurrence now, or the retry of an
    # occurrence that failed now.
    held_at = _NOW + env.runner.backup_retry_delay if held == "retry" else _NOW
    # Beside a held prune, other servers' backups that come due once it is held, and
    # fill the rest of the cap, succeed: their prunes do not wait for A's.
    then = held_at + dt.timedelta(seconds=30)
    others = [_stopped_server() for _ in range(3 if held == "prune" else 0)]
    other_backups = [
        _schedule(
            server,
            action=ScheduleAction.BACKUP,
            only_when_running=False,
            next_run_at=then,
        )
        for server in others
    ]
    due = held_at + dt.timedelta(minutes=1)
    command = _schedule(
        b1, action=ScheduleAction.COMMAND, command="say hi", next_run_at=due
    )
    restart = _schedule(b1, action=ScheduleAction.RESTART, next_run_at=due)
    start = _schedule(b2, action=ScheduleAction.START, next_run_at=due)
    for server in (a, b1, b2, *others):
        env.uow.servers.seed(server)
    for schedule in (backup, command, restart, start, *other_backups):
        env.uow.schedules.seed(schedule)
    loop, stopping = _start_loop(env)
    if held == "retry":
        await _until(lambda: bool(_runs(env, backup)))
        assert _runs(env, backup) == [ScheduleRunOutcome.FAILURE]
        clock.set(held_at)
    await asyncio.wait_for(hold.entered.wait(), 5)
    held_rows = _runs(env, backup)
    clock.set(then)
    await _until(lambda: all(_runs(env, s) for s in other_backups))

    # A's run is held. B's schedules come due a minute into it, and several minutes
    # of it are still to come.
    clock.set(due)
    await _until(lambda: all(_runs(env, s) for s in (command, restart, start)))

    assert {s.action: _started_at(env, s) for s in (command, restart, start)} == {
        ScheduleAction.COMMAND: [due],
        ScheduleAction.RESTART: [due],
        ScheduleAction.START: [due],
    }
    assert _runs(env, backup) == held_rows
    hold.release.set()
    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=_LONG_DRAIN)
    # A held prune comes after its backup's record.
    ended = held_rows if held == "prune" else [*held_rows, ScheduleRunOutcome.SUCCESS]
    assert _runs(env, backup) == ended


async def test_a_servers_own_schedule_waits_for_its_held_run_and_is_not_stale() -> None:
    clock = FakeClock(_NOW)
    store = _HangingArchiveStore("write")
    env = _env(clock=clock, backup_store=store)
    server = _running_server()
    backup = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    due = _NOW + dt.timedelta(minutes=1)
    command = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(60),
        next_run_at=due,
    )
    env.uow.servers.seed(server)
    for schedule in (backup, command):
        env.uow.schedules.seed(schedule)
    loop, stopping = _start_loop(env)
    await asyncio.wait_for(store.entered.wait(), 5)

    # The every-minute command comes due a minute into the backup, and many ticks
    # pass.
    clock.set(due)
    await asyncio.sleep(0.2)
    assert [kind for kind, _, _ in env.control_plane.dispatched] == ["snapshot"]
    assert _rows(env, command) == []

    # The backup ends seven minutes in, past the late-run grace of the command, and
    # more of its occurrences have passed meanwhile: it runs once, late.
    ended = _NOW + dt.timedelta(minutes=7)
    assert ended - due > LATE_RUN_GRACE
    clock.set(ended)
    store.release.set()
    await _until(lambda: bool(_runs(env, command)))

    assert _rows(env, command) == [(ScheduleRunOutcome.SUCCESS, None)]
    assert _started_at(env, command) == [ended]
    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=_LONG_DRAIN)


async def test_a_failed_poll_during_its_servers_run_does_not_make_a_wait_stale() -> (
    None
):
    store = _HangingArchiveStore("write")
    env = _env(backup_store=store)
    server = _running_server()
    backup = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    due = _NOW + dt.timedelta(seconds=10)
    command = _schedule(
        server,
        action=ScheduleAction.COMMAND,
        command="say hi",
        cadence=Cadence.from_interval(60),
        next_run_at=due,
    )
    env.uow.servers.seed(server)
    for schedule in (backup, command):
        env.uow.schedules.seed(schedule)
    poll = _Fails(env.uow.schedules, "list_due")

    # Each is the loop's own tick, which does not wait for the runs it starts.
    await RunScheduleTick.tick(env.runner)
    await asyncio.wait_for(store.entered.wait(), 5)
    # The command comes due during the backup, and the first tick after its due
    # instant fails its poll; the next passes the busy server over.
    poll.down = True
    env.clock.set(_NOW + _TICK)
    with pytest.raises(RuntimeError):
        await RunScheduleTick.tick(env.runner)
    poll.down = False
    env.clock.set(_NOW + 2 * _TICK)
    await RunScheduleTick.tick(env.runner)
    assert _rows(env, command) == []

    # The backup ends seven minutes in, past the late-run grace of the command, and
    # the first tick after it fails its poll too.
    ended = _NOW + dt.timedelta(minutes=7)
    assert ended - due > LATE_RUN_GRACE
    env.clock.set(ended)
    store.release.set()
    await env.runner.wait_for_runs()
    poll.down = True
    with pytest.raises(RuntimeError):
        await RunScheduleTick.tick(env.runner)
    poll.down = False
    env.clock.set(ended + _TICK)
    await RunScheduleTick.tick(env.runner)
    await env.runner.wait_for_runs()

    assert _rows(env, command) == [(ScheduleRunOutcome.SUCCESS, None)]


@pytest.mark.parametrize("outage", ["database", "poll"])
async def test_what_comes_due_after_its_servers_run_ended_can_be_stale(
    outage: str,
) -> None:
    uow = OutageUnitOfWork()
    store = _HangingArchiveStore("write")
    env = _env(backup_store=store, uow=uow)
    server = _running_server()
    backup = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    ended = _NOW + dt.timedelta(seconds=30)
    due = ended + dt.timedelta(minutes=1)
    restart = _schedule(server, action=ScheduleAction.RESTART, next_run_at=due)
    env.uow.servers.seed(server)
    for schedule in (backup, restart):
        env.uow.schedules.seed(schedule)
    poll = _Fails(env.uow.schedules, "list_due")
    error = DatabaseOutageError if outage == "database" else RuntimeError

    # Each is the loop's own tick, which does not wait for the runs it starts.
    await RunScheduleTick.tick(env.runner)
    await asyncio.wait_for(store.entered.wait(), 5)
    # The backup is in flight at the next tick. The whole database goes down before
    # it; or only the poll fails, from just after it.
    env.clock.set(_NOW + _TICK)
    if outage == "database":
        uow.down = True
        with pytest.raises(error):
            await RunScheduleTick.tick(env.runner)
    else:
        await RunScheduleTick.tick(env.runner)
        poll.down = True
    env.clock.set(ended)
    store.release.set()
    await env.runner.wait_for_runs()

    # The restart comes due after the backup ended, and the polls fail until it is
    # past its late-run grace.
    at = ended + _TICK
    while at - due <= LATE_RUN_GRACE:
        env.clock.set(at)
        with pytest.raises(error):
            await RunScheduleTick.tick(env.runner)
        at += _TICK
    uow.down = poll.down = False
    env.clock.set(at)
    await RunScheduleTick.tick(env.runner)
    await env.runner.wait_for_runs()

    assert _rows(env, restart) == [(ScheduleRunOutcome.SKIPPED, "occurrence too stale")]


@pytest.mark.parametrize(
    ("action", "due_in", "outage", "back"),
    [
        (ScheduleAction.RESTART, 25, "poll", dt.timedelta(hours=3)),
        (ScheduleAction.RESTART, 25, "poll", dt.timedelta(minutes=12)),
        (ScheduleAction.START, 10, "database", dt.timedelta(hours=3)),
    ],
)
async def test_an_outage_after_its_servers_run_can_make_a_wait_stale(
    action: ScheduleAction, due_in: int, outage: str, back: dt.timedelta
) -> None:
    uow = OutageUnitOfWork()
    store = _HangingArchiveStore("write")
    env = _env(
        backup_store=store,
        uow=uow,
        control_plane=FakeControlPlane(place_to=_WORKER),
    )
    # A restart of a running server, or a start of one at rest.
    server = (
        _running_server() if action is ScheduleAction.RESTART else _stopped_server()
    )
    backup = _schedule(
        server,
        action=ScheduleAction.BACKUP,
        only_when_running=False,
        next_run_at=_NOW - dt.timedelta(seconds=10),
    )
    waiting = _schedule(
        server, action=action, next_run_at=_NOW + dt.timedelta(seconds=due_in)
    )
    env.uow.servers.seed(server)
    for schedule in (backup, waiting):
        env.uow.schedules.seed(schedule)
    poll = _Fails(env.uow.schedules, "list_due")
    error = DatabaseOutageError if outage == "database" else RuntimeError

    # Each is the loop's own tick, which does not wait for the runs it starts.
    await RunScheduleTick.tick(env.runner)
    await asyncio.wait_for(store.entered.wait(), 5)
    # The occurrence comes due during the backup. The whole database goes down before
    # the next tick; or only the poll fails, from just after it.
    env.clock.set(_NOW + _TICK)
    if outage == "database":
        uow.down = True
        with pytest.raises(error):
            await RunScheduleTick.tick(env.runner)
    else:
        await RunScheduleTick.tick(env.runner)
        poll.down = True
    # The backup ends half a minute in, and the polls fail until ``back``.
    env.clock.set(_NOW + dt.timedelta(seconds=30))
    store.release.set()
    await env.runner.wait_for_runs()
    at = _NOW + 2 * _TICK
    while at < _NOW + back:
        env.clock.set(at)
        with pytest.raises(error):
            await RunScheduleTick.tick(env.runner)
        at += _TICK
    uow.down = poll.down = False
    env.clock.set(_NOW + back)
    await RunScheduleTick.tick(env.runner)
    await env.runner.wait_for_runs()

    assert _rows(env, waiting) == [(ScheduleRunOutcome.SKIPPED, "occurrence too stale")]


async def test_long_runs_stay_capped_across_ticks_and_a_command_does_not_wait() -> None:
    from mc_server_dashboard_api.servers.application.schedule_runner import (
        _MAX_CONCURRENT_RUNS,
    )

    clock = FakeClock(_NOW)
    store = _HangingArchiveStore("write")
    env = _env(clock=clock, backup_store=store)

    def _backup_due(at: dt.datetime) -> Schedule:
        server = _stopped_server()
        schedule = _schedule(
            server,
            action=ScheduleAction.BACKUP,
            only_when_running=False,
            next_run_at=at,
        )
        env.uow.servers.seed(server)
        env.uow.schedules.seed(schedule)
        return schedule

    for _ in range(_MAX_CONCURRENT_RUNS):
        _backup_due(_NOW - dt.timedelta(seconds=10))
    later = _NOW + dt.timedelta(minutes=1)
    one_more = _backup_due(later)
    talking = _running_server()
    command = _schedule(
        talking, action=ScheduleAction.COMMAND, command="say hi", next_run_at=later
    )
    env.uow.servers.seed(talking)
    env.uow.schedules.seed(command)
    loop, stopping = _start_loop(env)
    await _until(lambda: len(store.hanging) == _MAX_CONCURRENT_RUNS)

    # A fifth backup and a command come due a minute into the four held ones.
    clock.set(later)
    await _until(lambda: bool(_runs(env, command)))
    await asyncio.sleep(0.1)

    assert _started_at(env, command) == [later]
    assert len(store.hanging) == _MAX_CONCURRENT_RUNS
    assert _runs(env, one_more) == []
    store.release.set()
    await _until(lambda: bool(_runs(env, one_more)))
    assert _runs(env, one_more) == [ScheduleRunOutcome.SUCCESS]
    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=_LONG_DRAIN)


@pytest.mark.parametrize("held", ["its own", "another server's"])
async def test_a_tick_recording_an_owed_backup_runs_others_beside_a_held_prune(
    held: str,
) -> None:
    clock = FakeClock(_NOW)
    store = FakeBackupArchiveStore()
    env = _env(
        clock=clock,
        backup_store=store,
        control_plane=FakeControlPlane(place_to=_WORKER),
    )
    a = _stopped_server()
    z = _stopped_server()
    b1 = _running_server()
    b2 = _stopped_server()
    # The prune held: A's, whose backup's record is owed, or Z's, whose backup ran
    # beside A's.
    hold = _HangingPrune(
        uow=FakeUnitOfWork(servers=env.uow.servers, backups=env.uow.backups),
        backup_store=store,
        audit=env.audit,
        held=a.id if held == "its own" else z.id,
    )
    env.runner.make_prune = lambda: hold
    owed, beside = (
        _schedule(
            server,
            action=ScheduleAction.BACKUP,
            cadence=_HOURLY,
            only_when_running=False,
            next_run_at=_NOW - dt.timedelta(seconds=10),
        )
        for server in (a, z)
    )
    due = _NOW + dt.timedelta(minutes=1)
    restart = _schedule(b1, action=ScheduleAction.RESTART, next_run_at=due)
    start = _schedule(b2, action=ScheduleAction.START, next_run_at=due)
    for server in (a, z, b1, b2):
        env.uow.servers.seed(server)
    for schedule in (owed, beside, restart, start):
        env.uow.schedules.seed(schedule)
    outage = _RecordsFail(env, of=owed)
    loop, stopping = _start_loop(env)
    await _until(lambda: owed.id in env.runner._owed and bool(_runs(env, beside)))
    if held == "another server's":
        await asyncio.wait_for(hold.entered.wait(), 5)

    # A's backup ran and its record is owed. The database is back as B's schedules
    # come due: a tick records A's backup, and its prune follows.
    outage.down = False
    clock.set(due)
    await _until(lambda: all(_runs(env, s) for s in (restart, start)))

    assert {s.action: _started_at(env, s) for s in (restart, start)} == {
        ScheduleAction.RESTART: [due],
        ScheduleAction.START: [due],
    }
    assert _runs(env, owed) == [ScheduleRunOutcome.SUCCESS]
    assert hold.entered.is_set()
    hold.release.set()
    async with asyncio.timeout(5):
        await drain_schedule_loop(loop, stopping, drain_seconds=_LONG_DRAIN)


class _HeldDelete(FakeBackupRepository):
    """Holds the row delete of backup ``held`` until ``release``: a prune stalled with
    its unit of work's block open."""

    def __init__(self) -> None:
        super().__init__()
        self.held: BackupId | None = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def delete(self, backup_id: BackupId) -> None:
        if backup_id == self.held:
            self.entered.set()
            await self.release.wait()
        await super().delete(backup_id)


async def test_two_prunes_that_overlap_do_not_share_a_session() -> None:
    backups = _HeldDelete()
    store = FakeBackupArchiveStore()
    env = _env(backup_store=store, uow=FakeUnitOfWork(backups=backups))
    # A block entered while another of the same unit of work is open fails, as a
    # second prune on the session of a first would.
    env.runner.make_prune = lambda: PruneScheduledBackups(
        uow=SessionTrackingUnitOfWork(servers=env.uow.servers, backups=backups),
        backup_store=store,
        audit=env.audit,
    )
    a = _stopped_server()
    b = _stopped_server()
    old: dict[ServerId, Backup] = {}
    for server in (a, b):
        server.backup_retention = {"keep_last": 1}
        env.uow.servers.seed(server)
        old[server.id] = _scheduled_backup(env, server, _NOW - dt.timedelta(days=1))
    backups.held = old[a.id].id
    # A's backup is due now and B's a tick later, so B's prune runs while A's is held.
    for server, at in ((a, _NOW - dt.timedelta(seconds=10)), (b, _NOW + _TICK)):
        env.uow.schedules.seed(
            _schedule(
                server,
                action=ScheduleAction.BACKUP,
                only_when_running=False,
                next_run_at=at,
            )
        )

    # Each is the loop's own tick, which does not wait for the runs it starts.
    await RunScheduleTick.tick(env.runner)
    await asyncio.wait_for(backups.entered.wait(), 5)
    env.clock.set(_NOW + _TICK)
    await RunScheduleTick.tick(env.runner)
    await _until(lambda: old[b.id].id not in backups.by_id)

    assert old[b.id].id not in backups.by_id
    assert old[a.id].id in backups.by_id
    backups.release.set()
    await env.runner.wait_for_runs()
    assert old[a.id].id not in backups.by_id
