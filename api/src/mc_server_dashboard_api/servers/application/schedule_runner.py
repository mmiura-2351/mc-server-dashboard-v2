"""The general-scheduler runner.

:class:`RunScheduleTick` is one pass of the scheduler's lifespan loop. It polls the
schedules that are due (``enabled AND next_run_at <= now``, plus any pending backup
retry), executes each through :class:`ExecuteScheduleAction`, records a run-history
row, advances ``next_run_at``, audits and notifies. Every action goes through the
existing lifecycle, command and backup use cases; the mapping to them and the
classification of the outcome live in :class:`ExecuteScheduleAction`, which knows
nothing of time triggers.

Outcomes:

* **skipped**: the action's precondition was unmet. A ``command``, ``stop`` or
  ``restart`` of a server that is not settled-running, a ``start`` of one that is
  not at rest, a ``backup`` with ``only_when_running`` of one that is at rest, or any
  action while the server is transitional. So is a ``backup`` of a server at rest
  whose store is still at the generation of its newest sound scheduled backup, with
  the detail ``unchanged``: :class:`CreateBackup` decides it under the lifecycle lock
  and writes nothing. Recorded, but neither audited nor notified, with one exception:
  a ``backup`` refused because the store's capacity is ``low`` (detail ``storage
  low``) sends one ``schedule_skipped`` notice, then stays silent until the schedule
  records any other outcome.
* **failure**: the use case was refused or raised, or the Worker was unavailable.
  Every occurrence is recorded and audited, but only the first of a run of failures
  notifies (``_notifying``), and the next success sends one recovery notice. A skip
  leaves that state untouched.
* **unknown**: the action may still take effect, but the run cannot confirm it. That is
  a command, stop or restart the Worker left unanswered (no answer in time, or its
  session ended while the command awaited the answer), a start whose intent still
  stands after the error, or a stop the Worker refused ``BUSY``, whose intent stands
  too. An unanswered command may also have been dropped unsent from the outbound
  queue; the API cannot tell. The reconciler re-sends the start once the assigned
  Worker is connected, and converges the stop. Audited and notified like a failure,
  under its own outcome, and never retried. A failure after an unknown notifies once
  more, as an escalation; an unknown after a failure stays silent.

  Every other error is a failure, including a backup whose snapshot went unanswered:
  the archive is written only after the snapshot returns, so no backup exists. So is
  a start whose row re-read, which tells an intent that stands from a reverted one,
  raised: it records ``outcome check failed`` and advances rather than re-execute
  every tick. ``COMMAND_DROPPED`` is a failure too, though whether the command ran is
  uncertain (CONTROL_PLANE.md Section 7): the Worker answered, its usual cause is a
  packet the game server dropped without running it, and the run history shows the
  ``command_dropped`` detail for a failure where it would hide it for an unknown.
* **success**: otherwise.

Advance: ``next_run_at`` moves to the first occurrence strictly after the run finished,
whatever its outcome, so a tick never re-runs an occurrence that ran. The exception is
a backup of a server at rest that a stop still holds for its final snapshot, which
:class:`CreateBackup` refuses (``server_assigned``), as an archive taken then would lack
that snapshot. Nothing was attempted, so the occurrence is deferred: no run row, no
advance, and the next tick runs it again. The deferral is bounded by
``deferral_bound``, since the row may stay held for as long as the Worker refuses the
snapshot. The wiring passes ``reconciler.grace_seconds``, which outlasts the stop's own
final snapshot (``create_app`` warns when it does not exceed
``control.snapshot_timeout_seconds``), though not the one the reconciler may take once
the grace lapses. Past the bound, timed from the first deferral, the occurrence is
recorded as SKIPPED ``server_assigned`` and advances. A pending backup retry is deferred
and bounded the same way, without advancing. An occurrence skipped this way takes a
pending retry with it only when that retry is already due, since it would meet the same
hold; a retry not yet due stays armed for its own time.

Missed runs: a non-``backup`` occurrence executes only while it is at most
:data:`LATE_RUN_GRACE` past its due instant at the tick that starts its run. A staler
one is recorded as SKIPPED and advances: a stop that was due hours ago must not stop
tonight's players. An occurrence that came due after the previous tick began is never
stale: no outage delayed it. Nor is one that waited for a slot of the cap below. One
that came due while an earlier run of its own server was in flight is judged as if it
came due when that run ended, so the wait for that run never makes it stale, but a delay
after it can. One that came due after that run ended is judged as any other. A
``backup`` has no cut-off: however late, it fires once, and advancing past the present
coalesces every missed occurrence into that one catch-up.

Concurrency: a tick does not wait for the runs it starts. It hands each server's due
schedules, then its due backup retries, to a task of that server's own, and returns. A
server whose task is still running is passed over: its schedules stay due, and the
first tick after the task ends polls them again. So the runs of one server stay serial,
and a run that takes minutes holds only its own server's later schedules. At most
:data:`_MAX_CONCURRENT_RUNS` starts, stops, restarts and backups, a backup retry
included, run at once across all servers and ticks; a ``command`` takes no slot. A
successful backup's retention prune runs in its slot, after its record. Each run gets
its own :class:`ExecuteScheduleAction` from ``make_execute``, and each prune its own
:class:`PruneScheduledBackups` from ``make_prune``, so tasks never share a unit of
work's session, and a prune that stalls holds only its own server and slot. The prunes
of one server run in its task, one at a time. A prune that a policy write starts runs
outside the runner: the per-server lifecycle lock, which each prune holds while it
reads, selects and deletes, keeps it apart from the runner's. Within one task, a
``command`` or ``backup`` runs before a ``start``, ``stop`` or ``restart``, whichever
came due first; each rank keeps the poll's ``(next_run_at, id)`` order. Those three
return with the server starting or stopped, where a command or backup may be skipped.
The order holds only within one poll: a backup that comes due in a later tick, while the
server is still starting, is skipped ``server transitional``.

Backup retry: a failed ``backup`` occurrence arms one in-memory retry
:data:`_BACKUP_RETRY_DELAY` later, unless it failed with :class:`BackupCorruptError` or
:class:`BackupTooLargeError`, which a retry is expected to meet again
(``ActionResult.retryable``). The retry is recorded, but never moves ``next_run_at``
and never arms another. An unknown outcome arms none, since a retry could
repeat the action. The retry is spent once it has run, or once its claim finds the
schedule deleted, disabled or no longer a backup. A claim that raises, or an execution
whose first server read raises, has attempted nothing, so the retry stays armed for the
next tick.

Delivery is at most once per process, and at least once across a restart. The run
executes before its record and its advance, which commit in one transaction. When that
transaction raises, canonically on a database that is down, the run stays owed in memory
with its outcome and times: each later tick records it again before its poll, and the
schedule runs neither the occurrence nor a backup retry while it is owed. The record
that commits advances the schedule as if it had committed when the run finished. So an
occurrence that came due meanwhile is polled in the same tick, under the missed-run rule
above. The tick does not prune after a backup it records: the server's next task does,
before its runs, so a prune that stalls does not hold the tick. A skip the runner
decides itself, stale or past a deferral's bound, attempted nothing, so its record is
not owed: the next tick evaluates it again.

A restart or crash loses the owed record. An owed occurrence then runs once more, a
non-``backup`` one only within :data:`LATE_RUN_GRACE`. A replayed ``backup`` is
accepted, though it is one more archive, which takes storage and can push an older
backup out of a keep-last retention (one of a server at rest whose store has not changed
is skipped ``unchanged``). An owed retry does not run again: its occurrence had
advanced.

After a restart the API marks every running server ``unknown`` until its Worker reports
it, which can take longer than the first tick does. A Worker that restarted too then
reports the server ``stopped``, and the reconciler starts it again after its grace. So
an action other than a start, on a server under a running intent that has not been seen
``running`` since the API started, is deferred like a held backup. The same bound ends
it, with the skip its precondition gives, and a non-``backup`` occurrence ends sooner,
once it is stale. Two such servers are not waited for: one its Worker reports
``unknown``, as after a failed stop, and one whose crash the reconciler does not restart
(:meth:`Server.crash_not_restarted`).

A run keeps the id it was given when it finished, and its row is inserted once per id.
So when a COMMIT applied although it raised, the record retried after it writes no
second row. A retry's skip past the bound keeps its id while its deferral stands, for
the same reason. The audit event and the notification go out after the record that
returns, so once. A backup's FAILURE run can stand beside a complete backup:
:class:`CreateBackup` keeps the archive of a row whose COMMIT was sent but not
confirmed, and still raises.

A schedule edited or deleted mid-run: the runner claims a due schedule just before it
dispatches it, re-reading the row under ``SELECT ... FOR UPDATE`` in a short
transaction, which waits for a delete or edit still in flight. One deleted, disabled or
rescheduled since the poll is not dispatched, and one edited in another way runs as
edited. The transaction that records the run locks
the row too: a delete arriving meanwhile waits for it and cascades the run away, and one
that committed earlier leaves nothing to record on, though the action is still audited.
Neither lock is held across the dispatch: start, stop and backup can take minutes, and a
transaction open that long would block the schedule's delete and edit and contend with
the per-server lifecycle lock. So a delete that commits between the claim and the
dispatch does not stop the run.

One schedule's exception never stops the tick: each is isolated and logged, and each
run's record and advance commit in a transaction of their own.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.operations import (
    SCHEDULE_RUN,
    TARGET_SCHEDULE,
)
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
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
from mc_server_dashboard_api.servers.application.lifecycle_refusals import (
    LIFECYCLE_REFUSALS,
)
from mc_server_dashboard_api.servers.application.storage_backend_errors import (
    is_storage_backend_error,
)
from mc_server_dashboard_api.servers.domain.backup import BackupSource
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandStatus,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupCorruptError,
    BackupStorageLowError,
    BackupStorageUnavailableError,
    BackupTooLargeError,
    BackupUnchangedError,
    BackupUnsettledError,
    CommandDispatchError,
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
    NoEligibleWorkerError,
    PinnedWorkerUnavailableError,
    ServerAssignedError,
    ServerError,
    ServerNotRunningError,
)
from mc_server_dashboard_api.servers.domain.next_run_calculator import NextRunCalculator
from mc_server_dashboard_api.servers.domain.notifier import ServerNotifier
from mc_server_dashboard_api.servers.domain.schedule import (
    MAX_WARNING_OFFSET_MINUTES,
    WARNING_COMMAND_PREFIX,
    Schedule,
    ScheduleAction,
    ScheduleId,
    ScheduleRun,
    ScheduleRunId,
    ScheduleRunOutcome,
    WarningStep,
    next_interval_run,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
)

_LOG = logging.getLogger(__name__)

# The run-history cap per schedule, pruned after every insert.
_HISTORY_CAP = 50
# How long after a failed backup occurrence its one retry runs.
_BACKUP_RETRY_DELAY = dt.timedelta(minutes=30)
# How often a record that stays owed is logged at WARNING again.
_OWED_WARNING_INTERVAL = dt.timedelta(hours=1)
# The notification kind a client routes on. Its notice carries the action and the
# outcome, FAILURE or UNKNOWN.
_NOTIFY_KIND = "schedule_failed"
# The recovery notice's kind, sent when a schedule that notified a failure succeeds
# again. It carries the action.
_NOTIFY_KIND_RECOVERED = "schedule_recovered"
# The kind of the notice for a backup skipped because the store is low. It carries the
# action and the skip's detail.
_NOTIFY_KIND_SKIPPED = "schedule_skipped"
# The skip detail of a backup CreateBackup refused for a low store, the only
# skip that is notified.
_STORAGE_LOW = "storage low"

# How late a non-backup occurrence may still execute: enough for the loop's tick
# (``schedule.tick_seconds`` is at most this) and a brief API restart, yet short enough
# that an occurrence an outage missed does not fire hours late.
LATE_RUN_GRACE = dt.timedelta(seconds=300)

# How many starts, stops, restarts and backups, a backup retry included, run at once
# across all servers and ticks. A command takes no slot. The runs of one server are
# serial.
_MAX_CONCURRENT_RUNS = 4

# The floor of the warning-send grace: how late a due player warning may still broadcast
# (:func:`effective_warning_grace`). A step whose offset exceeds the tick fires at worst
# one tick late, unless a warning pass itself runs long, on a Worker slow to answer a
# ``say``, or the server is mid-transition, where the step waits for it to run again
# within the grace. A step whose whole send window passes unsent, such as an offset
# smaller than a coarse tick or a schedule enabled once it has passed, is logged
# instead of broadcast late: a late warning is worthless.
WARNING_GRACE_FLOOR = dt.timedelta(seconds=60)


def effective_warning_grace(tick_seconds: float) -> dt.timedelta:
    """The warning-send grace for a runner loop ticking every ``tick_seconds``.

    At least one tick wide, so a warn instant between two healthy ticks is still within
    the grace at the next one; floored at :data:`WARNING_GRACE_FLOOR` for finer ticks.
    """

    return max(WARNING_GRACE_FLOOR, dt.timedelta(seconds=tick_seconds))


# Use-case errors that mean the action's precondition was unmet at dispatch: the state
# changed after the runner's pre-check, or a backup found nothing changed or the store
# low. Classified as a skip, not a failure.
_SKIP_ERRORS = (
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
    ServerNotRunningError,
    BackupUnsettledError,
    BackupUnchangedError,
    BackupStorageLowError,
)


def _is_running(server: Server) -> bool:
    """Whether ``server`` is settled-running (desired+observed running, assigned)."""

    return (
        server.desired_state is DesiredState.RUNNING
        and server.observed_state is ObservedState.RUNNING
        and server.assigned_worker_id is not None
    )


def _precondition_skip(
    server: Server, action: ScheduleAction, *, only_when_running: bool | None
) -> str | None:
    """Return a skip reason if ``action``'s precondition is unmet, else ``None``.

    ``command`` / ``stop`` / ``restart`` need a settled-running server; ``start``
    needs an at-rest one; ``backup`` needs either, or only a settled-running one when
    ``only_when_running`` is set. So no action lands on a server that is starting,
    stopping or restarting, or that crashed while it was meant to run.
    :class:`CreateBackup`'s own gate is stricter at rest: it also refuses a server that
    a Worker still holds, or whose delete did not finish.
    """

    if action is ScheduleAction.START:
        return None if server.is_at_rest() else "server not stopped"
    if action is ScheduleAction.BACKUP:
        if _is_running(server):
            return None
        if server.is_at_rest():
            return "server not running" if only_when_running else None
        return "server transitional"
    return None if _is_running(server) else "server not running"


def _coming_back(
    server: Server, reset_at: dt.datetime | None, *, seen_running: bool
) -> bool:
    """Whether ``server`` is meant to run and is still to come back from a restart of
    the API: it has not been ``seen_running`` since the startup reset at ``reset_at``.

    One a Worker reports ``unknown``, as after a failed stop, carries a later stamp than
    the reset's own ``unknown``, and does not count. Neither does one that nothing
    starts again.
    """

    if reset_at is None or server.desired_state is not DesiredState.RUNNING:
        return False
    if server.observed_state is ObservedState.UNKNOWN:
        return server.observed_at is None or server.observed_at <= reset_at
    return not seen_running and not server.crash_not_restarted()


def _skip_detail(exc: ServerError) -> str:
    """Sanitized skip reason for a precondition exception raced at dispatch."""

    if isinstance(exc, ServerNotRunningError):
        return "server not running"
    if isinstance(exc, BackupUnsettledError):
        return "server transitional"
    if isinstance(exc, BackupUnchangedError):
        return "unchanged"
    if isinstance(exc, BackupStorageLowError):
        return _STORAGE_LOW
    return "precondition changed"


def _failure_detail(exc: ServerError) -> str:
    """Sanitized failure note for the run row — never the raw Worker message.

    The raw Worker text stays in the logs; the recorded ``detail`` is a stable category
    (a ``CommandDispatchError``'s sanitized ``reason`` where present, or a coarse
    fallback).
    """

    if isinstance(exc, CommandDispatchError):
        return exc.reason or "dispatch failed"
    if isinstance(exc, WorkerUnavailableError):
        # ``upload_may_be_live`` is set only for a command not answered in time,
        # and ``session_ended_in_flight`` for one whose Worker disconnected while it
        # awaited its answer; neither is set for a Worker that is not connected.
        if exc.upload_may_be_live:
            return "worker timed out"
        if exc.session_ended_in_flight:
            return "worker disconnected"
        return "worker unavailable"
    if isinstance(exc, NoEligibleWorkerError):
        return "no eligible worker"
    if isinstance(exc, PinnedWorkerUnavailableError):
        # The server is pinned to a Worker that cannot take it.
        return "pinned worker unavailable"
    if isinstance(exc, BackupCorruptError):
        return "backup corrupt"
    if isinstance(exc, BackupTooLargeError):
        return "backup too large"
    if isinstance(exc, BackupStorageUnavailableError):
        return "storage unavailable"
    return _refusal_reason(exc) or "action failed"


def _refusal_reason(exc: Exception) -> str | None:
    """The reason the HTTP routes answer for a lifecycle refusal, if ``exc`` is one."""

    refusal = LIFECYCLE_REFUSALS.get(type(exc))
    return None if refusal is None else refusal[1]


def _unexpected_detail(exc: Exception) -> str:
    """Sanitized category for a non-``ServerError`` raised mid-execution.

    Names a start without its JAR as the HTTP start does.

    Tells a storage timeout from a storage-backend error for a botocore error that
    reached here untranslated, and falls back to the exception's class name. Never the
    message, which can name an endpoint URL, key or bucket path: that stays in the
    traceback logged separately.
    """

    if is_storage_backend_error(exc):
        name = type(exc).__name__
        return "storage timeout" if "Timeout" in name else "storage error"
    return _refusal_reason(exc) or type(exc).__name__


@dataclass(frozen=True)
class ActionResult:
    """The classified outcome of one :class:`ExecuteScheduleAction` call.

    ``community_id`` is the scope of the acted-on server, carried so the runner can
    scope the audit entry without re-loading the row. ``None`` on a skip only: when the
    server has vanished, or when the runner decided the skip itself.
    """

    outcome: ScheduleRunOutcome
    detail: str | None
    community_id: CommunityId | None
    # Whether a FAILURE is worth the one-shot backup retry. False for a corrupt working
    # set or one too large to archive, which a re-archive is expected to meet again;
    # True for a fault that may heal.
    retryable: bool = True


@dataclass(frozen=True)
class Deferred:
    """An action :class:`ExecuteScheduleAction` did not attempt, owed at the next tick.

    A backup of a server at rest that a stop still holds for its final snapshot, or an
    action on a server that is still to come back from a restart of the API. Not an
    outcome: the runner records no run row and does not advance, until the deferral
    outlasts its bound (module docstring).

    ``detail`` is what the skip recorded past the bound says. ``coming_back`` tells the
    second kind.
    """

    detail: str = "server_assigned"
    coming_back: bool = False

    def skipped(self) -> ActionResult:
        """The skip past the bound. No community: a skip is not audited."""

        return ActionResult(ScheduleRunOutcome.SKIPPED, self.detail, None)


@dataclass(frozen=True)
class _Ran:
    """An occurrence or backup retry the runner executed, with what its record needs.

    ``schedule`` is the schedule as polled: its ``next_run_at`` is the occurrence that
    ran, which guards the record's advance. ``run_id`` is the id of its run row, minted
    once, so a record that is retried writes no second row. A ``retry`` records without
    advancing.
    """

    schedule: Schedule
    result: ActionResult
    started_at: dt.datetime
    finished_at: dt.datetime
    run_id: ScheduleRunId
    retry: bool = False


@dataclass(frozen=True)
class ExecuteScheduleAction:
    """Map a schedule action to its existing use case and classify the outcome.

    Knows nothing of time triggers: it takes a server, an action and the action's
    payload, not a :class:`Schedule`. It loads the server once to evaluate the
    precondition and to source the community scope the use cases require.
    """

    uow: UnitOfWork
    send_command: SendServerCommand
    start_server: StartServer
    stop_server: StopServer
    restart_server: RestartServer
    create_backup: CreateBackup
    # When the startup reset ran (:class:`ResetUnverifiableObservedStates`), or ``None``
    # until it has.
    startup_reset_at: Callable[[], dt.datetime | None] = lambda: None
    # Whether a server has been observed running since the API started.
    seen_running: Callable[[ServerId], bool] = lambda _server_id: False

    async def __call__(
        self,
        *,
        server_id: ServerId,
        action: ScheduleAction,
        command: str | None,
        only_when_running: bool | None,
    ) -> ActionResult | Deferred:
        async with self.uow:
            server = await self.uow.servers.get_by_id(server_id)
        if server is None:
            # The FK cascade removes a schedule with its server, so this is a rare
            # race: skip quietly rather than notify.
            return ActionResult(ScheduleRunOutcome.SKIPPED, "server not found", None)
        community_id = server.community_id
        reason = _precondition_skip(server, action, only_when_running=only_when_running)
        if reason is not None:
            if action is not ScheduleAction.START and _coming_back(
                server,
                self.startup_reset_at(),
                seen_running=self.seen_running(server_id),
            ):
                return Deferred(reason, coming_back=True)
            return ActionResult(ScheduleRunOutcome.SKIPPED, reason, community_id)
        try:
            await self._dispatch(server, action, command)
        except _SKIP_ERRORS as exc:
            return ActionResult(
                ScheduleRunOutcome.SKIPPED, _skip_detail(exc), community_id
            )
        except ServerError as exc:
            if action is ScheduleAction.BACKUP and isinstance(exc, ServerAssignedError):
                # A server at rest that a stop still holds, which CreateBackup refused
                # under the lifecycle lock.
                return Deferred()
            _LOG.warning(
                "scheduled %s for server %s failed: %r",
                action.value,
                server_id.value,
                exc,
            )
            try:
                may_have_run = await self._may_have_run(server_id, action, exc)
            except Exception:  # noqa: BLE001 - the occurrence must still be recorded
                # The start's row re-read raised (canonically a database error).
                # Escaping would leave no run row and no advance, and the occurrence
                # would re-execute every tick.
                _LOG.exception(
                    "scheduled %s for server %s: its outcome check raised",
                    action.value,
                    server_id.value,
                )
                return ActionResult(
                    ScheduleRunOutcome.FAILURE, "outcome check failed", community_id
                )
            outcome = (
                ScheduleRunOutcome.UNKNOWN
                if may_have_run
                else ScheduleRunOutcome.FAILURE
            )
            return ActionResult(
                outcome,
                _failure_detail(exc),
                community_id,
                retryable=not isinstance(
                    exc, (BackupCorruptError, BackupTooLargeError)
                ),
            )
        except Exception as exc:  # noqa: BLE001 - every execution error is a run outcome
            # An unexpected error, such as an OS failure mid-archive or a database error
            # inside the use case, is still a failure of this occurrence. Escaping would
            # leave no run row and no advance, and the occurrence would re-execute every
            # tick. The recorded detail is a sanitized category (_unexpected_detail).
            _LOG.exception(
                "scheduled %s for server %s raised unexpectedly",
                action.value,
                server_id.value,
            )
            return ActionResult(
                ScheduleRunOutcome.FAILURE, _unexpected_detail(exc), community_id
            )
        return ActionResult(ScheduleRunOutcome.SUCCESS, None, community_id)

    async def _may_have_run(
        self, server_id: ServerId, action: ScheduleAction, exc: ServerError
    ) -> bool:
        """Whether a failed action may still take effect.

        A backup never: :class:`CreateBackup` awaits the snapshot before it writes the
        archive, so whatever an unanswered snapshot did, no backup exists.

        A start can exactly while its intent stands, whatever the error, and the row
        tells: :class:`StartServer` reverts the intent of a start that will not happen,
        and keeps it, with the assignment, where the Worker may have started the server
        or will take the start later. The reconciler re-sends such a start once the
        assigned Worker is connected.

        A stop the Worker refused ``BUSY`` can: :class:`StopServer` never reverts its
        intent, which the reconciler converges.

        A command, stop or restart can otherwise only when the Worker left it
        unanswered: no answer in time (``upload_may_be_live``), or its session ended
        while the command awaited the answer (``session_ended_in_flight``). Those flags
        cover a command dropped unsent from the outbound queue too, and the API cannot
        tell. A Worker that was not connected at dispatch never ran it, and every other
        answered refusal stays a failure (``COMMAND_DROPPED`` too: see the module
        docstring). That includes a stop refused for another reason, though the
        reconciler still converges its intent.
        """

        if action is ScheduleAction.BACKUP:
            return False
        if action is ScheduleAction.START:
            async with self.uow:
                server = await self.uow.servers.get_by_id(server_id)
            return server is not None and server.desired_state is DesiredState.RUNNING
        if (
            action is ScheduleAction.STOP
            and isinstance(exc, CommandDispatchError)
            and exc.status is CommandStatus.BUSY
        ):
            return True
        return isinstance(exc, WorkerUnavailableError) and (
            exc.upload_may_be_live or exc.session_ended_in_flight
        )

    async def _dispatch(
        self, server: Server, action: ScheduleAction, command: str | None
    ) -> None:
        community_id = server.community_id
        server_id = server.id
        if action is ScheduleAction.COMMAND:
            # A command schedule always carries a line (the Schedule entity invariant).
            assert command is not None
            await self.send_command(
                community_id=community_id, server_id=server_id, line=command
            )
        elif action is ScheduleAction.START:
            await self.start_server(community_id=community_id, server_id=server_id)
        elif action is ScheduleAction.STOP:
            await self.stop_server(community_id=community_id, server_id=server_id)
        elif action is ScheduleAction.RESTART:
            await self.restart_server(community_id=community_id, server_id=server_id)
        else:  # ScheduleAction.BACKUP
            await self.create_backup(
                community_id=community_id,
                server_id=server_id,
                source=BackupSource.SCHEDULED,
                created_by=None,
            )


@dataclass
class RunScheduleTick:
    """One pass of the scheduler loop.

    One instance serves the whole lifespan loop, as it holds state across ticks: the
    pending backup retries, the deferrals, the owed records and prunes, and the notified
    schedules.
    All of it is in memory, so a restart loses it.
    """

    uow: UnitOfWork
    make_execute: Callable[[], ExecuteScheduleAction]
    send_command: SendServerCommand
    # The warning pass's own unit of work: it runs beside the tick, and a unit of work
    # holds one session at a time.
    warning_uow: UnitOfWork
    calculator: NextRunCalculator
    audit: AuditRecorder
    notifier: ServerNotifier
    clock: Clock
    # How long an action waits on a server a stop still holds, or that has not run since
    # the API started, before it is recorded as skipped: the wiring passes
    # reconciler.grace_seconds.
    deferral_bound: dt.timedelta
    history_cap: int = _HISTORY_CAP
    backup_retry_delay: dt.timedelta = _BACKUP_RETRY_DELAY
    # How late a due player warning may still broadcast; the wiring derives it from the
    # loop's tick via effective_warning_grace.
    warning_grace: dt.timedelta = WARNING_GRACE_FLOOR
    # Builds the retention prune after any successful backup, a regular occurrence or
    # the one-shot retry: one per prune, so prunes never share a unit of work's
    # session. Optional so callers without retention wiring are unaffected.
    make_prune: Callable[[], PruneScheduledBackups] | None = None
    # Per-schedule pending backup retry: its armed instant, and the run id of its skip
    # past a deferral's bound once that skip is decided, until a deferral starts over,
    # else None.
    _backup_retry: dict[ScheduleId, tuple[dt.datetime, ScheduleRunId | None]] = field(
        default_factory=dict
    )
    # Per schedule, a due backup retry a held occurrence's skip took, with that skip's
    # run id, while the skip's record raised. The next tick puts the retry back unless a
    # row with that id stands for it.
    _taken_retry: dict[
        ScheduleId, tuple[tuple[dt.datetime, ScheduleRunId | None], ScheduleRunId]
    ] = field(default_factory=dict)
    # Per schedule, the action that is deferred and when it was first deferred: the
    # occurrence's due instant or the retry's armed one. A deferral of another instant
    # starts over. Dropped once the deferral ends in a run or a recorded skip, or the
    # schedule is gone.
    _deferred: dict[ScheduleId, tuple[dt.datetime, dt.datetime]] = field(
        default_factory=dict
    )
    # Per schedule, the occurrence or backup retry that ran but whose record raised, and
    # when that was last logged at WARNING. Dropped once the record returns.
    _owed: dict[ScheduleId, tuple[_Ran, dt.datetime]] = field(default_factory=dict)
    # Per schedule, the armed instant of a backup retry whose claim raised: later ticks
    # that fail to claim it log at DEBUG only. Dropped once a claim returns, and with
    # the retry or the schedule.
    _retry_unclaimed: dict[ScheduleId, dt.datetime] = field(default_factory=dict)
    # Schedules in a failing state, each with the outcome already notified, so a
    # sustained failure notifies once. A FAILURE or UNKNOWN notifies only when the id is
    # absent, or to escalate an UNKNOWN to a FAILURE; the next SUCCESS clears the entry
    # and sends one recovery notice. A deleted schedule's entry goes at the next tick's
    # poll at the latest. A restart may notify a failure again.
    _notifying: dict[ScheduleId, ScheduleRunOutcome] = field(default_factory=dict)
    # Schedules whose ``storage low`` skip has been notified: the next one stays silent
    # until the schedule records any other outcome.
    _skip_notified: set[ScheduleId] = field(default_factory=set)
    # Warning steps already sent, skipped or missed, keyed by (schedule, occurrence,
    # offset): each step fires once, but a restart may re-send one still within its
    # grace. The tick prunes the entries of past occurrences.
    _warned: set[tuple[ScheduleId, dt.datetime, int]] = field(default_factory=set)
    # When the previous tick began: an occurrence that came due after it is not stale.
    _last_tick_at: dt.datetime | None = field(default=None, repr=False)
    # Serializes every use of ``uow``, by the tick and by the server tasks, as a unit of
    # work holds one session at a time.
    _bookkeeping_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # Per server, the retention prune that a backup's record made by the tick owes: the
    # schedule that ran it and the server's community. The server's next task runs it
    # first, so the tick never waits for a prune.
    _owed_prunes: dict[ServerId, tuple[Schedule, CommunityId]] = field(
        default_factory=dict, repr=False
    )
    # Per server, the task running what a tick found due for it, and when that tick
    # began. A tick starts none for a server that has one: its schedules stay due, and
    # a later tick polls them again.
    _lanes: dict[ServerId, tuple[asyncio.Task[None], dt.datetime]] = field(
        default_factory=dict, repr=False
    )
    # Per server, its last task that ended: when the tick that started it began, and
    # when it ended. What came due in between waited for it, so is judged as if it came
    # due when the task ended.
    _last_lane: dict[ServerId, tuple[dt.datetime, dt.datetime]] = field(
        default_factory=dict, repr=False
    )
    # Caps the starts, stops, restarts and backups in flight, across ticks.
    _long_runs: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(_MAX_CONCURRENT_RUNS), repr=False
    )

    async def tick(self) -> None:
        now = self.clock.now()
        prev_tick_at = self._last_tick_at
        self._last_tick_at = now
        # First the records earlier ticks owe: one that commits advances its schedule
        # from when it ran, so the poll below lists it again only for an occurrence that
        # came due meanwhile.
        for ran, warned_at in list(self._owed.values()):
            await self._record_owed(ran, warned_at)
        for schedule_id in list(self._taken_retry):
            await self._settle_taken_retry(schedule_id)
        # The backup retries that have come due, by their schedule's server, and those
        # of a schedule deleted since, which has none.
        retries: dict[ServerId, list[ScheduleId]] = defaultdict(list)
        orphaned: list[ScheduleId] = []
        async with self._bookkeeping_lock, self.uow:
            due = await self.uow.schedules.list_due(now)
            # A schedule deleted between ticks never reaches the claim or the record
            # that forget it, so look up each one still notifying or deferred. The due
            # poll cannot say: a failing or held schedule is not due at every tick. Only
            # that state goes: a pending backup retry still reaches its claim, which
            # logs the delete.
            gone = [
                schedule_id
                for schedule_id in {
                    *self._notifying,
                    *self._deferred,
                    *self._skip_notified,
                }
                if await self.uow.schedules.get_ref(schedule_id) is None
            ]
            handled = {schedule.id for schedule in due}
            # Each backup retry that has come due, but not beside an occurrence of its
            # schedule that is due too, nor while its schedule's record is owed.
            for schedule_id, (retry_at, _skip_id) in list(self._backup_retry.items()):
                if (
                    schedule_id in handled
                    or schedule_id in self._owed
                    or retry_at > now
                ):
                    continue
                ref = await self.uow.schedules.get_ref(schedule_id)
                if ref is None:
                    orphaned.append(schedule_id)
                else:
                    retries[ref.server_id].append(schedule_id)
            # list_due may have quarantined a corrupt row (disabled it), so commit:
            # rolled back, it would be quarantined again every tick.
            await self.uow.commit()
        # Nothing awaits from here until the server tasks are started. A task claims and
        # records under the lock the poll held, so the poll saw what a task changed, or
        # that task is still running and its server is passed over. A task that ended in
        # an await here would be started again from a poll that is out of date.
        for schedule_id in gone:
            self._notifying.pop(schedule_id, None)
            self._deferred.pop(schedule_id, None)
            self._skip_notified.discard(schedule_id)

        by_server: dict[ServerId, list[Schedule]] = defaultdict(list)
        for schedule in due:
            if schedule.id in self._owed:
                # It ran already: only its record is retried, never the run.
                continue
            by_server[schedule.server_id].append(schedule)
        # A command or backup runs before a start, stop or restart (module docstring).
        # The sort is stable, so each rank keeps the poll's (next_run_at, id) order.
        lifecycle = (ScheduleAction.START, ScheduleAction.STOP, ScheduleAction.RESTART)
        for group in by_server.values():
            group.sort(key=lambda schedule: schedule.action in lifecycle)

        for server_id in dict.fromkeys([*by_server, *retries, *self._owed_prunes]):
            if server_id in self._lanes:
                # Its earlier runs are still in flight. What is due stays due, and a
                # prune stays owed, for the first tick after they end.
                continue
            lane = asyncio.create_task(
                self._run_lane(
                    self._owed_prunes.pop(server_id, None),
                    by_server[server_id],
                    retries[server_id],
                    now,
                    prev_tick_at,
                    self._last_lane.get(server_id),
                )
            )
            self._lanes[server_id] = (lane, now)
            lane.add_done_callback(partial(self._lane_ended, server_id))
        # Drop the sent-state of past occurrences, so it stays bounded, but not of one
        # still due: it waits for its run, which would read its sent steps as missed.
        # Here rather than in the warning pass, which runs beside the tick.
        waiting = {(schedule.id, schedule.next_run_at) for schedule in due}
        self._warned = {
            key for key in self._warned if key[1] > now or key[:2] in waiting
        }
        # The retry of a schedule deleted since: its claim logs the delete and drops it.
        for schedule_id in orphaned:
            await self._retry(schedule_id)

    def _lane_ended(self, server_id: ServerId, _lane: asyncio.Task[None]) -> None:
        _lane, started = self._lanes.pop(server_id)
        self._last_lane[server_id] = (started, self.clock.now())

    async def _run_lane(
        self,
        owed_prune: tuple[Schedule, CommunityId] | None,
        schedules: list[Schedule],
        retries: list[ScheduleId],
        now: dt.datetime,
        prev_tick_at: dt.datetime | None,
        waited: tuple[dt.datetime, dt.datetime] | None,
    ) -> None:
        """Run one server's owed prune, then its due schedules, then its due backup
        retries, in order.

        A prune, start, stop, restart, backup or retry waits for a slot of the cap on
        long runs; a command does not.
        """

        if owed_prune is not None:
            async with self._long_runs:
                await self._prune(*owed_prune)
        for schedule in schedules:
            try:
                if schedule.action is ScheduleAction.COMMAND:
                    await self._run_due(schedule, now, prev_tick_at, waited)
                else:
                    async with self._long_runs:
                        await self._run_due(schedule, now, prev_tick_at, waited)
            except Exception:  # noqa: BLE001 - one schedule must not stop the others
                _LOG.exception(
                    "schedule %s failed this tick; continuing", schedule.id.value
                )
        for schedule_id in retries:
            async with self._long_runs:
                await self._retry(schedule_id)

    async def _retry(self, schedule_id: ScheduleId) -> None:
        """Run the schedule's pending backup retry, as it stands now.

        Read here rather than at the poll: a later tick drops the retry of a schedule
        deleted while it waited for its slot.
        """

        pending = self._backup_retry.get(schedule_id)
        if pending is None:
            return
        try:
            await self._run_retry(schedule_id, *pending)
        except Exception:  # noqa: BLE001 - one schedule must not stop the others
            _LOG.exception("schedule %s retry failed; continuing", schedule_id.value)

    async def wait_for_runs(self) -> None:
        """Wait for the runs in flight to end.

        Returns at once, without yielding, when there are none.
        """

        if self._lanes:
            await asyncio.wait([lane for lane, _started in self._lanes.values()])

    async def cancel_runs(self) -> None:
        """Cancel the runs in flight, and wait for them to end.

        A cancelled backup deletes the archive it wrote before it ends.
        """

        for lane, _started in self._lanes.values():
            lane.cancel()
        await self.wait_for_runs()

    async def _run_due(
        self,
        schedule: Schedule,
        now: dt.datetime,
        prev_tick_at: dt.datetime | None,
        waited: tuple[dt.datetime, dt.datetime] | None,
    ) -> None:
        if schedule.action is not ScheduleAction.BACKUP and self._is_stale(
            schedule, now, prev_tick_at, waited
        ):
            # Recorded as SKIPPED and advanced, with last_run_at unchanged.
            stale_now = self.clock.now()
            lateness = now - schedule.next_run_at if schedule.next_run_at else None
            _LOG.warning(
                "schedule %s: %s occurrence due %s is %s late; skipping",
                schedule.id.value,
                schedule.action.value,
                schedule.next_run_at,
                lateness,
            )
            self._deferred.pop(schedule.id, None)
            stale_result = ActionResult(
                ScheduleRunOutcome.SKIPPED, "occurrence too stale", None
            )
            async with self._bookkeeping_lock:
                await self._record(
                    schedule,
                    stale_result,
                    stale_now,
                    stale_now,
                    run_id=ScheduleRunId.new(),
                    advance=True,
                    last_run_at=schedule.last_run_at,
                )
            return
        async with self._bookkeeping_lock:
            current = await self._claim(schedule.id, "run")
        if current is None:
            return
        if not current.enabled or current.next_run_at != schedule.next_run_at:
            _LOG.info(
                "schedule %s was disabled or rescheduled before its run; "
                "not dispatched",
                schedule.id.value,
            )
            return
        # An edit since the poll that kept the occurrence applies to this run.
        schedule = current
        # A warning step still unsent now will not fire, as the warning pass lists only
        # occurrences still ahead: its window fell between two coarse ticks, a restart
        # lost the sent-state, or the step was held while its server stayed
        # mid-transition. Name each such step before the action runs, once for an
        # occurrence that is deferred.
        occurrence = schedule.next_run_at
        if occurrence is not None and not self._waiting(schedule.id, occurrence):
            for step in schedule.warning_steps:
                if (schedule.id, occurrence, step.offset_minutes) not in self._warned:
                    self._log_missed_step(schedule, step)
        result, started_at, finished_at = await self._execute(schedule)
        gave_up = False
        if isinstance(result, Deferred):
            assert occurrence is not None  # list_due predicate guarantees non-None
            if not self._deferral_outlived(
                schedule, occurrence, finished_at, "occurrence", result
            ):
                return
            gave_up = True
            why = result
            result = why.skipped()
        else:
            # The hold, if there was one, has ended.
            self._deferred.pop(schedule.id, None)
        ran = _Ran(schedule, result, started_at, finished_at, ScheduleRunId.new())
        taken = None
        if gave_up:
            # One skipped run stands for the backup the schedule owes: a retry already
            # due would meet the same hold. One not yet due keeps its own time. Taken
            # before the record, which can raise although its COMMIT applied and
            # advanced the occurrence.
            pending = self._backup_retry.get(schedule.id)
            if pending is not None and pending[0] <= now:
                taken = self._backup_retry.pop(schedule.id)
                self._retry_unclaimed.pop(schedule.id, None)
        try:
            recorded = await self._settle(ran)
        except Exception:
            if not gave_up:
                # A precondition skip is owed too, so it is recorded as decided. A skip
                # past the bound attempted nothing, so it is decided again.
                self._owe(ran)
            elif taken is not None:
                # Whether the skip's row stands for the retry is unknown until the next
                # tick looks it up.
                self._taken_retry[schedule.id] = (taken, ran.run_id)
            raise
        if gave_up:
            self._end_deferral(schedule, "occurrence", why, recorded=recorded)

    async def _settle_taken_retry(self, schedule_id: ScheduleId) -> None:
        """Put back a due retry a skip took, unless the skip's row stands for it.

        The skip's record raised, so whether its COMMIT applied is unknown. Its row
        exists only when it did: the retry stays gone. Otherwise the retry is pending
        again, and a tick that decides the same skip takes it again. A lookup that
        raises leaves it to the next tick.
        """

        retry, skip_id = self._taken_retry[schedule_id]
        try:
            async with self._bookkeeping_lock, self.uow:
                runs = await self.uow.schedule_runs.list_for_schedule(schedule_id)
        except Exception:  # noqa: BLE001 - still unknown; the next tick looks again
            _LOG.debug(
                "schedule %s: could not look up the skip that took its backup "
                "retry; looked up again next tick",
                schedule_id.value,
                exc_info=True,
            )
            return
        del self._taken_retry[schedule_id]
        if all(run.id != skip_id for run in runs):
            self._backup_retry[schedule_id] = retry

    async def _settle(self, ran: _Ran, *, owe_prune: bool = False) -> bool:
        """Record and advance an occurrence that ran, then arm its retry and prune.

        A backup retry is only recorded and pruned after. With ``owe_prune``, the prune
        is left to the server's next task. Returns :meth:`_record`'s answer. A record
        that raises propagates, with nothing else done.
        """

        schedule = ran.schedule
        async with self._bookkeeping_lock:
            recorded = await self._record(
                schedule,
                ran.result,
                ran.started_at,
                ran.finished_at,
                run_id=ran.run_id,
                advance=not ran.retry,
                last_run_at=ran.started_at,
            )
        if recorded and not ran.retry and schedule.action is ScheduleAction.BACKUP:
            self._reschedule_retry(schedule.id, ran.result, ran.finished_at)
        community_id = self._prune_due(schedule, ran.result)
        if community_id is not None:
            if owe_prune:
                self._owed_prunes[schedule.server_id] = (schedule, community_id)
            else:
                await self._prune(schedule, community_id)
        return recorded

    def _owe(self, ran: _Ran) -> None:
        """Keep a run whose record raised owed, for later ticks to record.

        It ran, and a second run would repeat it, so only the record is retried.
        """

        schedule = ran.schedule
        self._owed[schedule.id] = (ran, self.clock.now())
        _LOG.warning(
            "schedule %s: the %s run of its %s could not be recorded; "
            "the record is retried each tick, and the %s is not run again",
            schedule.id.value,
            ran.result.outcome.value,
            schedule.action.value,
            schedule.action.value,
        )

    async def _record_owed(self, ran: _Ran, warned_at: dt.datetime) -> None:
        """Record an occurrence or backup retry that ran on an earlier tick.

        With the outcome and times of that run. A record that raises again leaves it
        owed, logged at WARNING at most once per :data:`_OWED_WARNING_INTERVAL` since
        ``warned_at``, and at DEBUG on the ticks between: a record that keeps failing
        while the poll works holds the schedule until a restart, so it must stay
        visible. The prune a recorded backup owes is left to its server's next task:
        the tick does not wait for it.
        """

        schedule = ran.schedule
        try:
            recorded = await self._settle(ran, owe_prune=True)
        except Exception:  # noqa: BLE001 - owed until a later tick records it
            now = self.clock.now()
            if now - warned_at < _OWED_WARNING_INTERVAL:
                _LOG.debug(
                    "schedule %s: its owed run still could not be recorded",
                    schedule.id.value,
                    exc_info=True,
                )
                return
            self._owed[schedule.id] = (ran, now)
            _LOG.warning(
                "schedule %s: the %s run of its %s is still not recorded, owed "
                "for %s; the record is retried each tick",
                schedule.id.value,
                ran.result.outcome.value,
                schedule.action.value,
                now - ran.finished_at,
                exc_info=True,
            )
            return
        # Dropped on any return: a schedule deleted since has nothing left to record on,
        # and _record said so.
        del self._owed[schedule.id]
        if recorded:
            _LOG.info(
                "schedule %s: the owed %s run of its %s is recorded, %s after it ran",
                schedule.id.value,
                ran.result.outcome.value,
                schedule.action.value,
                self.clock.now() - ran.finished_at,
            )

    async def _run_retry(
        self,
        schedule_id: ScheduleId,
        retry_at: dt.datetime,
        skip_id: ScheduleRunId | None,
    ) -> None:
        try:
            async with self._bookkeeping_lock:
                schedule = await self._claim(schedule_id, "backup retry")
        except Exception:  # noqa: BLE001 - a claim that raises attempted nothing
            # Nothing was attempted, so the retry stays armed for the next tick. Only
            # its first failing tick warns: a poll on a database that is down logs that
            # outage every tick.
            if self._retry_unclaimed.get(schedule_id) == retry_at:
                _LOG.debug(
                    "schedule %s: its backup retry still could not be claimed; "
                    "it is kept for the next tick",
                    schedule_id.value,
                    exc_info=True,
                )
                return
            self._retry_unclaimed[schedule_id] = retry_at
            _LOG.warning(
                "schedule %s: its backup retry could not be claimed; "
                "it is kept for the next tick",
                schedule_id.value,
                exc_info=True,
            )
            return
        self._retry_unclaimed.pop(schedule_id, None)
        if (
            schedule is None
            or not schedule.enabled
            or schedule.action is not ScheduleAction.BACKUP
        ):
            self._backup_retry.pop(schedule_id, None)
            return
        # _execute raises only before the dispatch, canonically when its first server
        # read meets a database that is down, so the retry stays armed for the next
        # tick.
        result, started_at, finished_at = await self._execute(schedule)
        gave_up = False
        if isinstance(result, Deferred):
            if not self._deferral_outlived(
                schedule, retry_at, finished_at, "retry", result
            ):
                # Not spent: nothing was attempted. A deferral within its bound has
                # decided no skip, so the id of one decided before it started over is
                # dropped.
                self._backup_retry[schedule_id] = (retry_at, None)
                return
            gave_up = True
            why = result
            result = why.skipped()
            # Armed until the skipped run is recorded: a record that fails leaves it to
            # the next tick, still past the bound. The skip keeps the id it got first
            # while its deferral stands, so a record whose COMMIT applied although it
            # raised leaves the one row.
            run_id = ScheduleRunId.new() if skip_id is None else skip_id
            self._backup_retry[schedule_id] = (retry_at, run_id)
        else:
            # One-shot: spent once it ran, whatever its outcome, a skip included. The
            # next regular occurrence takes over.
            self._backup_retry.pop(schedule_id, None)
            # The hold, if there was one, has ended.
            self._deferred.pop(schedule_id, None)
            run_id = ScheduleRunId.new()
        # Recorded without advancing: it is a catch-up for the failed occurrence, not a
        # new occurrence.
        ran = _Ran(schedule, result, started_at, finished_at, run_id, retry=True)
        try:
            recorded = await self._settle(ran)
        except Exception:
            if not gave_up:
                # Spent above, so only its record is retried.
                self._owe(ran)
            raise
        if gave_up:
            self._backup_retry.pop(schedule_id, None)
            self._end_deferral(schedule, "retry", why, recorded=recorded)

    def _deferral_outlived(
        self,
        schedule: Schedule,
        owed: dt.datetime,
        now: dt.datetime,
        what: str,
        why: Deferred,
    ) -> bool:
        """Note a deferred action; whether it has been deferred past the bound.

        ``owed`` is the instant the deferred action was due. Its first deferral is
        logged at INFO, and each later tick only checks the bound. Past it the caller
        records the action as skipped, then ends the deferral with
        :meth:`_end_deferral`; a record that fails leaves it to the next tick, still
        past the bound.
        """

        deferred = self._deferred.get(schedule.id)
        if deferred is None or deferred[0] != owed:
            self._deferred[schedule.id] = (owed, now)
            _LOG.info(
                "schedule %s: server %s %s; %s %s deferred until it is %s, "
                "for at most %s",
                schedule.id.value,
                schedule.server_id.value,
                "has not run since the API started"
                if why.coming_back
                else "is at rest but still assigned to a Worker",
                schedule.action.value,
                what,
                "running" if why.coming_back else "released",
                self.deferral_bound,
            )
            return False
        return now - deferred[1] > self.deferral_bound

    def _end_deferral(
        self, schedule: Schedule, what: str, why: Deferred, *, recorded: bool
    ) -> None:
        """Forget a deferral given up past the bound.

        ``recorded`` is :meth:`_record`'s answer: ``False`` when the schedule
        was deleted, so no skipped run stands for the action.
        """

        self._deferred.pop(schedule.id, None)
        _LOG.warning(
            "schedule %s: server %s is still %s after %s; %s %s %s",
            schedule.id.value,
            schedule.server_id.value,
            "not running" if why.coming_back else "assigned to a Worker",
            self.deferral_bound,
            schedule.action.value,
            what,
            f"recorded as skipped ({why.detail})"
            if recorded
            else "given up; the schedule was deleted, so no run was recorded",
        )

    async def _claim(self, schedule_id: ScheduleId, what: str) -> Schedule | None:
        """Re-read the schedule under its row lock just before dispatching it.

        Returns its current state, or ``None``, logged at INFO, when it was deleted
        since the poll. The lock is released when the read's transaction ends; it only
        makes the read wait for a delete or edit still in flight (module docstring).
        """

        async with self.uow:
            current = await self.uow.schedules.lock(schedule_id)
        if current is None:
            _LOG.info(
                "schedule %s was deleted before its %s; not dispatched",
                schedule_id.value,
                what,
            )
            self._forget(schedule_id)
        return current

    def _forget(self, schedule_id: ScheduleId) -> None:
        """Drop the in-memory state of a schedule that no longer exists."""

        self._notifying.pop(schedule_id, None)
        self._skip_notified.discard(schedule_id)
        self._backup_retry.pop(schedule_id, None)
        self._taken_retry.pop(schedule_id, None)
        self._retry_unclaimed.pop(schedule_id, None)
        self._deferred.pop(schedule_id, None)

    def _prune_due(
        self, schedule: Schedule, result: ActionResult
    ) -> CommunityId | None:
        """The community of the server to prune after ``result``, or ``None`` when no
        prune follows: only a successful backup run prunes."""

        if (
            self.make_prune is None
            or schedule.action is not ScheduleAction.BACKUP
            or result.outcome is not ScheduleRunOutcome.SUCCESS
        ):
            return None
        return result.community_id

    async def _prune(self, schedule: Schedule, community_id: CommunityId) -> None:
        """Prune per the retention policy after a successful backup run of
        ``schedule``, with a prune of its own from ``make_prune``.

        A prune error is logged and swallowed, so it cannot turn the successful backup
        run into a failure, and nothing is notified. What was pruned is logged and
        audited inside :class:`PruneScheduledBackups`.
        """

        assert self.make_prune is not None  # _prune_due guarantees it
        try:
            await self.make_prune()(
                community_id=community_id, server_id=schedule.server_id
            )
        except Exception:  # noqa: BLE001 - prune must not fail the backup run
            _LOG.exception(
                "retention prune after schedule %s failed; continuing",
                schedule.id.value,
            )

    async def send_warnings(self) -> None:
        """Broadcast due player warnings for still-upcoming stop/restart runs.

        For each enabled stop/restart schedule whose occurrence T is ahead but within
        the maximum warning offset, broadcast every step whose warn instant (``T -
        offset``) has just arrived, as ``say <message>`` through
        :class:`SendServerCommand`. Best-effort: a server at rest or a failed dispatch
        is logged and skipped, with no run row and no effect on the occurrence at T; a
        server mid-transition holds the step for a later pass within the grace. The
        in-memory sent-state fires each step once.

        The schedule loop runs it in a task of its own, beside :meth:`tick`, on its own
        clock read, so an action that runs for minutes on any server does not delay
        another server's warning.
        """

        now = self.clock.now()
        until = now + dt.timedelta(minutes=MAX_WARNING_OFFSET_MINUTES)
        async with self.warning_uow:
            candidates = await self.warning_uow.schedules.list_warning_candidates(
                now, until
            )
            # The look-ahead may have quarantined a corrupt row, as the tick's poll may,
            # so commit.
            await self.warning_uow.commit()
        for schedule in candidates:
            try:
                await self._warn_schedule(schedule, now)
            except Exception:  # noqa: BLE001 - one schedule must not stop the tick
                _LOG.exception(
                    "warnings for schedule %s failed; continuing", schedule.id.value
                )

    async def _warn_schedule(self, schedule: Schedule, now: dt.datetime) -> None:
        occurrence = schedule.next_run_at
        assert occurrence is not None  # the look-ahead window guarantees it
        due: list[WarningStep] = []
        for step in schedule.warning_steps:
            key = (schedule.id, occurrence, step.offset_minutes)
            if key in self._warned:
                continue
            warn_at = occurrence - dt.timedelta(minutes=step.offset_minutes)
            if warn_at > now:
                continue  # not yet due
            if now - warn_at > self.warning_grace:
                # The whole send window passed unsent: the schedule was created or
                # enabled too late, the runner was down across the window, or the server
                # stayed mid-transition through it. Consume the step and log it once.
                self._warned.add(key)
                self._log_missed_step(schedule, step)
                continue
            due.append(step)
        if not due:
            return
        async with self.warning_uow:
            server = await self.warning_uow.servers.get_by_id(schedule.server_id)
        if server is not None and not _is_running(server) and not server.is_at_rest():
            # Mid-transition, such as another schedule's restart in flight: leave the
            # steps pending, so a later pass sends them once the server runs again, or
            # the grace check above consumes them.
            _LOG.debug(
                "schedule %s warnings held: server transitional", schedule.id.value
            )
            return
        # Consume each due step up front, whether it broadcasts or is skipped, so a
        # server at rest or a failed dispatch is never retried.
        for step in due:
            self._warned.add((schedule.id, occurrence, step.offset_minutes))
        if server is None or not _is_running(server):
            _LOG.debug(
                "schedule %s warnings skipped: server not running",
                schedule.id.value,
            )
            return
        for step in due:
            try:
                await self.send_command(
                    community_id=server.community_id,
                    server_id=schedule.server_id,
                    line=f"{WARNING_COMMAND_PREFIX}{step.message}",
                )
            except ServerError as exc:
                # A warning never fails the run it heralds.
                _LOG.info("schedule %s warning skipped: %r", schedule.id.value, exc)

    def _log_missed_step(self, schedule: Schedule, step: WarningStep) -> None:
        _LOG.warning(
            "schedule %s: %d-minute warning missed its send window; not sent",
            schedule.id.value,
            step.offset_minutes,
        )

    def _waiting(self, schedule_id: ScheduleId, owed: dt.datetime) -> bool:
        """Whether the action due at ``owed`` is deferred."""

        deferred = self._deferred.get(schedule_id)
        return deferred is not None and deferred[0] == owed

    async def _execute(
        self, schedule: Schedule
    ) -> tuple[ActionResult | Deferred, dt.datetime, dt.datetime]:
        started_at = self.clock.now()
        execute = self.make_execute()
        result = await execute(
            server_id=schedule.server_id,
            action=schedule.action,
            command=schedule.command,
            only_when_running=schedule.only_when_running,
        )
        finished_at = self.clock.now()
        return result, started_at, finished_at

    async def _record(
        self,
        schedule: Schedule,
        result: ActionResult,
        started_at: dt.datetime,
        finished_at: dt.datetime,
        *,
        run_id: ScheduleRunId,
        advance: bool,
        last_run_at: dt.datetime | None = None,
    ) -> bool:
        """Record the run (and advance it when ``advance``), then audit/notify.

        Returns whether the run was recorded: ``False`` when the schedule was deleted
        before the record could lock its row (module docstring). The audit and
        notification still go out, as the action did run. They go out only after the
        record's transaction, so a record retried after it raised emits them once, even
        when its COMMIT had applied and the retry inserts no row.
        """

        run = ScheduleRun(
            id=run_id,
            schedule_id=schedule.id,
            started_at=started_at,
            finished_at=finished_at,
            outcome=result.outcome,
            detail=result.detail,
        )
        async with self.uow:
            recorded = await self.uow.schedules.lock(schedule.id) is not None
            if recorded:
                await self.uow.schedule_runs.add(run)
                await self.uow.schedule_runs.prune_for_schedule(
                    schedule.id, keep=self.history_cap
                )
                if advance:
                    await self._advance(
                        schedule, after=finished_at, last_run_at=last_run_at
                    )
                await self.uow.commit()
        if not recorded:
            _LOG.info(
                "schedule %s was deleted during its run; run not recorded",
                schedule.id.value,
            )
        if result.outcome is ScheduleRunOutcome.SUCCESS:
            await self._audit(schedule, result.community_id, Outcome.SUCCESS)
            if self._notifying.pop(schedule.id, None) is not None:
                self.notifier.notify(
                    server_id=schedule.server_id,
                    kind=_NOTIFY_KIND_RECOVERED,
                    action=schedule.action,
                    detail=result.detail or "",
                )
        elif result.outcome in (ScheduleRunOutcome.FAILURE, ScheduleRunOutcome.UNKNOWN):
            await self._audit(schedule, result.community_id, Outcome.ERROR)
            # Notify only on the failing edge (``_notifying``). An unknown outcome
            # shares it, but its notice carries the outcome, so a UI does not say the
            # action failed: it may have run.
            notified = self._notifying.get(schedule.id)
            if notified is None or (
                notified is ScheduleRunOutcome.UNKNOWN
                and result.outcome is ScheduleRunOutcome.FAILURE
            ):
                self._notifying[schedule.id] = result.outcome
                self.notifier.notify(
                    server_id=schedule.server_id,
                    kind=_NOTIFY_KIND,
                    action=schedule.action,
                    outcome=result.outcome,
                    detail=result.detail or "",
                )
        # A ``storage low`` skip notifies on its edge; any other outcome re-arms it.
        if (
            result.outcome is ScheduleRunOutcome.SKIPPED
            and result.detail == _STORAGE_LOW
        ):
            if schedule.id not in self._skip_notified:
                self._skip_notified.add(schedule.id)
                self.notifier.notify(
                    server_id=schedule.server_id,
                    kind=_NOTIFY_KIND_SKIPPED,
                    action=schedule.action,
                    detail=_STORAGE_LOW,
                )
        else:
            self._skip_notified.discard(schedule.id)
        if not recorded:
            self._forget(schedule.id)
        return recorded

    async def _advance(
        self,
        schedule: Schedule,
        *,
        after: dt.datetime,
        last_run_at: dt.datetime | None,
    ) -> None:
        # Staged inside _record's transaction, so the run row and the advance commit
        # together. ``after`` is when the run finished. Not when the tick started: after
        # a slow run next_run_at could land in the past. Not the commit instant either:
        # a record owed since an earlier tick advances as if it had committed then, so
        # an occurrence that came due meanwhile is polled next, under the missed-run
        # rule. The UPDATE is guarded on enabled and next_run_at = fired_occurrence, so
        # it leaves a concurrent edit that moved next_run_at, and a concurrently
        # disabled schedule, as they are: no row matched is no error.
        fired = schedule.next_run_at
        assert fired is not None  # list_due predicate guarantees non-None
        await self.uow.schedules.advance_run_state(
            schedule.id,
            fired_occurrence=fired,
            next_run_at=self._next_after(schedule, after),
            last_run_at=last_run_at,
        )

    async def _audit(
        self,
        schedule: Schedule,
        community_id: CommunityId | None,
        outcome: Outcome,
    ) -> None:
        await self.audit.record(
            AuditEvent(
                operation=SCHEDULE_RUN,
                outcome=outcome,
                actor_id=None,
                community_id=community_id.value if community_id is not None else None,
                target_type=TARGET_SCHEDULE,
                target_id=schedule.id.value,
            )
        )

    def _reschedule_retry(
        self, schedule_id: ScheduleId, result: ActionResult, now: dt.datetime
    ) -> None:
        if result.outcome is ScheduleRunOutcome.FAILURE and result.retryable:
            self._backup_retry[schedule_id] = (now + self.backup_retry_delay, None)
        elif result.outcome is ScheduleRunOutcome.SUCCESS:
            self._backup_retry.pop(schedule_id, None)
            self._retry_unclaimed.pop(schedule_id, None)
        # Any other outcome leaves a pending retry untouched and arms none: a skip is
        # not a fresh failure, a retry could repeat an action whose outcome is unknown,
        # and a non-retryable failure would be met again.

    def _is_stale(
        self,
        schedule: Schedule,
        now: dt.datetime,
        prev_tick_at: dt.datetime | None,
        waited: tuple[dt.datetime, dt.datetime] | None,
    ) -> bool:
        """Whether the due occurrence is too old to still execute (non-backup).

        An occurrence that came due after ``prev_tick_at`` had no earlier tick to run
        in: no outage delayed it, so it is never stale. One that came due within
        ``waited``, while its server's last task was in flight, waited for that task:
        it is judged as if it came due when that task ended.
        """

        due = schedule.next_run_at
        if due is None:
            return False
        if waited is not None and waited[0] < due <= waited[1]:
            due = waited[1]
        if now - due <= LATE_RUN_GRACE:
            return False
        if prev_tick_at is not None and due > prev_tick_at:
            return False
        return True

    def _next_after(self, schedule: Schedule, after: dt.datetime) -> dt.datetime:
        interval = schedule.cadence.interval_seconds
        if interval is not None:
            return next_interval_run(
                schedule.id, interval_seconds=interval, after=after
            )
        assert schedule.cadence.cron is not None
        return self.calculator.next_after(
            schedule.cadence.cron, schedule.timezone, after
        )
