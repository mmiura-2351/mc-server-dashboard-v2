"""The general-scheduler runner (epic #649, issue #1838).

:class:`RunScheduleTick` is one pass of the scheduler's lifespan loop: it polls
the schedules that are due (``enabled AND next_run_at <= now``, plus any pending
backup retry) and executes each through :class:`ExecuteScheduleAction`, recording
a run-history row, advancing ``next_run_at``, auditing, and — on a genuine
failure — publishing an operator notification. It dispatches only through the
existing lifecycle / command / backup use cases (the epic's "no new execution
route" constraint); the mapping and the precondition/outcome classification live
in :class:`ExecuteScheduleAction`, which is kept free of any time-trigger concept
so the deferred crash-restart policy (#653) can reuse it.

Outcome taxonomy (owner-confirmed):

* **skipped** — the action's precondition was unmet: a ``command`` / ``stop`` /
  ``restart`` on a server that is not settled-running, a ``start`` on a server
  that is not at rest, a ``backup`` with ``only_when_running`` on a server that
  is at rest (issue #2236), or any action while the server is transitional. Recorded
  as an honest history row, *not* notified (nothing was attempted). So is a
  ``backup`` of a server at rest whose store is still at the generation of its
  newest scheduled backup, with the detail ``unchanged`` (issue #4083):
  :class:`CreateBackup` decides it under the lifecycle lock and writes nothing.
  A ``backup`` it refuses because the store's capacity is ``low`` is the one
  skip that is notified (issue #4151), with the detail ``storage low``: once
  per schedule, as a ``schedule_skipped`` notice, on the edge. Later ``storage
  low`` skips stay silent until the schedule records any other outcome, which
  re-arms it. In-memory, like ``_notifying`` below.
* **failure** — the dispatch reached the Worker / use case and was refused or the
  Worker was unavailable. Recorded and audited every occurrence; notified only on
  the failing *edge* (issue #2269): a schedule stuck failing every interval emits
  one operator toast for the whole incident, keyed by ``schedule_id`` in the
  in-memory ``_notifying`` map (no time window), and one recovery toast when the
  next success clears it. Skips leave that state untouched.
* **unknown** — the action may still take effect, but the run cannot confirm it
  (issues #3660, #3781). A command, stop or restart the Worker left unanswered:
  it did not answer in time, or its session ended while the command awaited the
  answer. Neither proves the command left the API, since one dropped unsent from
  the outbound queue looks the same, so both err toward unknown. A start whose
  intent still stands after the error: an unreachable Worker, a lost answer or a
  ``BUSY`` refusal at the start command, or a hydrate refused ``BUSY``,
  ``UNAVAILABLE`` or ``EXPIRED`` (issue #3890), after which the reconciler
  re-sends the start once the assigned Worker is connected (it skips the row
  while that Worker is gone). A stop the Worker refused ``BUSY``, whose intent
  stands too, which the reconciler converges (issue #3799). Audited and notified like a
  failure, under its own outcome, and never retried. It shares the failing edge,
  but a failure after an unknown notifies once more as an escalation; an unknown
  after a failure stays silent.

  Every other error stays a failure: a command, stop or restart whose Worker was
  not connected at dispatch or refused it (but for that ``BUSY`` stop), a start
  whose intent was reverted (its hydrate failed or went unanswered, or it was
  refused and compensated), and a backup whose snapshot failed or went unanswered
  (the archive is written only after the snapshot returns, so no backup exists).
  So is a start whose row re-read, which tells those apart, raised: it records
  ``outcome check failed`` and advances rather than re-execute every tick.
  ``COMMAND_DROPPED`` stays a failure too, though whether the command ran is
  uncertain (CONTROL_PLANE.md Section 7): the Worker answered, its usual cause is
  a packet the game server dropped without running it, and the run history shows
  the ``command_dropped`` detail for a failure where it would hide it for an
  unknown.
* **success** — otherwise. Clears any ``_notifying`` state and fires exactly one
  recovery notification when it ends a run of failures.

``next_run_at`` advances to the first occurrence strictly after the run
finished on every fired occurrence (success, failure, or skip) — there is no
tick-level re-run, with one exception. A backup of a server at rest that a stop
still holds for its final snapshot is refused by :class:`CreateBackup` (409
``server_assigned``, issue #3998): an archive taken then would lack that
snapshot. Nothing was attempted and the release is normally seconds away, so the
occurrence is deferred rather than skipped: no run row, no advance, and the next
tick runs it again. One INFO line opens the deferral. The deferral is bounded
(issue #4047), since the row may stay held for as long as the Worker refuses the
snapshot. The bound, ``deferral_bound``, is ``reconciler.grace_seconds``, which
outlasts the stop's own final snapshot (``create_app`` warns when it does not
exceed ``control.snapshot_timeout_seconds``). It does not outlast every snapshot:
once the grace lapses, the reconciler's recovery takes a final snapshot of its
own before it clears the row. Past the bound, timed from the first deferral, the
occurrence is recorded as SKIPPED ``server_assigned``, with one WARNING line, and
advances. A pending backup retry is deferred and bounded the same way, without
advancing. An occurrence skipped this way takes a pending retry with it only when
that retry is already due, since it would meet the same hold, and takes it before
its record (issue #4175); a retry not yet due stays armed for its own time. When
that record raises, the next tick looks the skip's row up by its id, and puts the
retry back unless the row exists (issue #4399).

Missed-run semantics: a non-``backup`` occurrence executes only while it is at
most :data:`LATE_RUN_GRACE` past its due instant; a staler occurrence does *not*
fire late — ``next_run_at`` is advanced past ``now`` and a SKIPPED run row is
recorded (a stop that was due hours ago must not stop tonight's players). A
``backup`` has no staleness cut-off: however late, it fires exactly once —
advancing past ``now`` coalesces every missed occurrence into that one catch-up.
An occurrence that became due *after* the previous tick began is never considered
stale: its lateness is self-inflicted by a long-running sibling, not an outage
(issue #1947).

Concurrency: due schedules are dispatched concurrently (up to
:data:`_MAX_CONCURRENT_RUNS`), grouped by server so same-server schedules remain
serial. Each concurrent run gets its own :class:`ExecuteScheduleAction` via the
``make_execute`` factory (#871 pattern) so UoW sessions are never shared across
tasks. Within a server's group, a ``command`` or ``backup`` runs before a
``start``, ``stop`` or ``restart`` (issue #4806), whichever came due first; each
of the two ranks keeps the poll's ``(next_run_at, id)`` order. Those three
return with the server starting or stopped, and a command or backup run after
them may then be skipped. The order holds only within one poll: a backup that
comes due in a later tick, while the server is still starting from a restart,
is skipped ``server transitional``.

Backup-only bounded retry: a failed ``backup`` occurrence arms one in-memory
retry ~30 minutes later (lost on restart — accepted). The retry records (and, on
failure, notifies) but never moves ``next_run_at``; it fires at most once, then
the schedule waits for its next occurrence. Only a failure arms it: an unknown
outcome may still have run, and a retry could repeat it. The retry is spent once
it has run, or once its claim (below) finds the schedule disabled or no longer a
backup. A claim that raises, canonically on a database still down, has attempted
nothing, and nor has an execution whose first server read raises: the retry
stays armed for the next tick (issue #4098). A claim that keeps raising logs one
WARNING line on its first tick, and DEBUG on the later ones. A retry whose record
raises is owed like an occurrence (below), without the advance (issue #4140): it
was spent before its record, so later ticks retry only the record, with the
retry's outcome and times, and the retry never runs again.

Delivery is at most once per process, and at least once across a restart (issue
#4108). The run executes before its record and its advance, which commit in one
transaction. When that transaction raises, canonically on a database that is
down, the occurrence stays owed in memory with the outcome and times of its run:
each later tick records it again before its poll, and the schedule runs neither
the occurrence nor a backup retry while it is owed. The record that commits
advances the schedule as if it had committed when the run finished, then arms
or clears the retry and prunes as the first attempt would have. So an occurrence
that came due while the record was owed is polled in the same tick, under the
missed-run rule above: a backup runs one catch-up for all of them, and a
non-backup occurrence past the late-run grace is recorded as SKIPPED. One
WARNING line, naming the run's outcome, marks the first failure, then one more
an hour while the record stays owed, naming how long; the ticks between log at
DEBUG. One INFO line marks the record that commits. A precondition skip
:class:`ExecuteScheduleAction` returns is owed like any other outcome, so the
decision is recorded once, as it was made. A skip the runner decides itself,
whether stale or past a deferral's bound, attempted nothing, so its record is
not owed: the next tick evaluates it again. An API restart or crash loses the
owed record. An owed occurrence then runs once more on restart, at most once per
restart. An owed retry does not: it was spent, and its occurrence had advanced,
so its record is lost with the audit event, notification and prune that would
follow it. The run keeps the id it was given when it finished, and its row is
inserted once per id (issue #4141): a COMMIT that applied although it raised,
its answer lost with the connection, leaves its row, and the record retried
after it writes no second one. A retry's skip past the bound keeps its id while
its deferral stands (issue #4166), so the next tick, deciding the same skip
again, writes no second row either. A deferral that starts over drops the id, so
the skip it ends in writes a row of its own (issue #4175). The audit event and
the notification go out once, after the record that returns.
Accepted: a replayed ``backup`` is one more archive, not a harmless duplicate. It
takes storage, and under a keep-last retention it can push an older backup out.
A replay of a server at rest whose store has not changed since the archive the
first run wrote is the exception: it is skipped ``unchanged`` (issue #4083).
A replayed lifecycle/command occurrence is bounded by the same
:data:`LATE_RUN_GRACE` staleness gate (a restart later than the grace advances
without executing). A backup's FAILURE run can also stand beside a complete
backup: :class:`CreateBackup` keeps the archive of a row whose COMMIT was sent
but not confirmed, and still raises (issue #4086). Running the occurrence once
bounds that to one backup per run, though the FAILURE arms the one-shot retry,
which can add another, unless the server is at rest, the row stands and the
store has not changed: the retry is then skipped ``unchanged``.

A schedule edited or deleted mid-run (issue #3314): the runner claims a due
schedule just before dispatching it, re-reading its row under ``SELECT ... FOR
UPDATE`` in a short transaction. A schedule deleted, disabled, or rescheduled
since the poll is not dispatched — one INFO line, no run row; the lock makes the
claim wait for a delete still in flight rather than read the row it is removing.
The run is then recorded and ``next_run_at`` advanced in one short transaction
that locks the row first: a delete arriving meanwhile waits for it and cascades
the run away, and one that committed earlier leaves nothing to record on — the
action is still audited, the run row skipped with one INFO line. Neither lock is
held across the dispatch: start, stop and backup can take minutes (hydrate,
final snapshot, archive), and a transaction open that long would block the
schedule's delete and edit and contend with the per-server lifecycle lock. So a
delete that commits between the claim and the dispatch is serialized after the
run, like one arriving during it: the action runs and is audited. The claim
advances nothing, so the delivery semantics above are unchanged.

One schedule's exception never stops the tick — each is isolated and logged, and
each schedule's run record and advance commit in a transaction of their own, so
a failure in one never rolls back another's.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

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
    ServerCreationIncompleteError,
    ServerError,
    ServerNotRunningError,
    SnapshotUploadInFlightError,
    WorkingSetTornError,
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

# The run-history cap per schedule (epic #649): pruned after every insert.
_HISTORY_CAP = 50
# One bounded retry ~30 minutes after a failed backup occurrence (owner-confirmed).
_BACKUP_RETRY_DELAY = dt.timedelta(minutes=30)
# How often a record that stays owed (issue #4108) is logged at WARNING again.
_OWED_WARNING_INTERVAL = dt.timedelta(hours=1)
# The notification discriminator a client routes on (issue #1836 payload). Its
# notice carries the action and the outcome, FAILURE or UNKNOWN (issue #3909).
_NOTIFY_KIND = "schedule_failed"
# The one-shot recovery discriminator, fired when a schedule that was notifying
# failures produces a success again (issue #2269). Its notice carries the action.
_NOTIFY_KIND_RECOVERED = "schedule_recovered"
# The discriminator of a backup skipped because the store is low (issue #4151).
# Its notice carries the action and the skip's detail.
_NOTIFY_KIND_SKIPPED = "schedule_skipped"
# The skip detail of a backup CreateBackup refused for a low store, the only
# skip that is notified.
_STORAGE_LOW = "storage low"

# How late a non-backup occurrence may still execute. Generous against the
# runner's tick resolution (~20 s) and a brief API restart, yet small against any
# human-meaningful cadence (the interval floor is one minute; cron is
# minute-granular), so a lifecycle/command occurrence missed by an outage never
# fires hours late — a daily 04:00 stop must not stop the evening's players.
# Anything staler advances with a SKIPPED run row.
LATE_RUN_GRACE = dt.timedelta(seconds=300)

# How many schedule executions may run concurrently within one tick (#1947).
# Same-server schedules are always serial within this bound.
_MAX_CONCURRENT_RUNS = 4

# The floor of the warning-send grace: how late a due player warning may still
# broadcast (issue #1839). The effective grace is derived at wiring time as
# max(floor, tick_seconds) — see :func:`effective_warning_grace` — so a step
# whose offset exceeds the tick fires at worst one tick late, and before the
# occurrence (the look-ahead only surfaces occurrences still ahead of the pass's
# clock read). The warning pass runs beside the tick, so a long action does not
# delay it (issue #4531). A warning pass that itself runs long, on a Worker slow
# to answer a ``say``, still delays its later sends and the next pass. A step
# due while its server is mid-transition waits for it to run again, within the
# grace (issue #4551). A step whose whole send window nonetheless passes unsent
# — an offset smaller than a coarse tick, or a schedule created/enabled after
# the warn instant — is consumed and logged instead of broadcast late: a
# warning that missed its moment is worthless, unlike the occurrence it heralds
# (LATE_RUN_GRACE). The in-memory sent-state makes each step fire once.
WARNING_GRACE_FLOOR = dt.timedelta(seconds=60)


def effective_warning_grace(tick_seconds: float) -> dt.timedelta:
    """The warning-send grace for a runner loop ticking every ``tick_seconds``.

    At least one tick wide, so a warn instant landing anywhere between two
    healthy ticks is still within its send window at the next one; floored at
    :data:`WARNING_GRACE_FLOOR` for finer ticks.
    """

    return max(WARNING_GRACE_FLOOR, dt.timedelta(seconds=tick_seconds))


# Use-case exceptions that mean the action's precondition was unmet at dispatch
# time (a state change raced the runner's pre-check, a backup found nothing
# changed, issue #4083, or the store low, issue #4151): classified as a skip,
# not a failure, so no failure notification fires.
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
    needs an at-rest one; ``backup`` needs either (only a *transitional* server is
    unsettled, matching :class:`CreateBackup`'s own gate) — or, when
    ``only_when_running`` is set (issue #2236), a settled-running one: an at-rest
    server then skips as "server not running". Every other case — the server
    mid-transition — is a skip, so a scheduled action never lands on a server
    that is starting, stopping, restarting, or crashed.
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

    Mirrors the ``command_dispatch`` posture: the raw Worker text stays in logs;
    the recorded ``detail`` is a stable category (a ``CommandDispatchError``'s
    sanitized ``reason`` where present, or a coarse fallback).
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
        # The server is pinned to a Worker that cannot take it (issue #4096).
        return "pinned worker unavailable"
    if isinstance(exc, BackupCorruptError):
        return "backup corrupt"
    if isinstance(exc, BackupTooLargeError):
        return "backup too large"
    if isinstance(exc, BackupStorageUnavailableError):
        return "storage unavailable"
    if isinstance(exc, SnapshotUploadInFlightError):
        # A start whose wait for the Worker's uploads used the hydrate budget
        # (issue #3950), named as the HTTP start answers it.
        return "upload_in_flight"
    if isinstance(exc, WorkingSetTornError):
        # A Worker holds the server's working set torn (issue #3204), named as
        # the HTTP start and the Worker's own refusal answer it.
        return "working_set_torn"
    if isinstance(exc, ServerCreationIncompleteError):
        # The server's create seed or import did not finish (issue #4065),
        # named as the HTTP start answers it.
        return "creation_incomplete"
    return "action failed"


def _is_storage_backend_error(exc: BaseException) -> bool:
    """Whether ``exc`` originates from the storage backend's S3 client (botocore).

    Detected by module rather than an ``import`` so the servers application layer
    keeps no dependency on the storage adapter's S3 library. Covers both
    ``botocore`` and its async wrapper ``aiobotocore``.
    """

    return any(
        cls.__module__.split(".", 1)[0] in ("botocore", "aiobotocore")
        for cls in type(exc).__mro__
    )


def _unexpected_detail(exc: BaseException) -> str:
    """Sanitized category for a non-``ServerError`` raised mid-execution (#2248).

    The backup seam only translates NotFound/IntegrityCheck; a raw storage-backend
    fault propagates here — a botocore read/connect timeout, or a 5xx like the
    SeaweedFS disk-full ``InternalError`` on ``UploadPart`` (the 2026-07-23 prod
    incident). Return a short, secret-free category so the dashboard can tell a
    storage timeout from a storage-backend error from any other fault; never an
    endpoint URL, key, or bucket path (those ride the botocore message, which stays
    in the traceback logged separately). Anything unrecognized falls back to the
    exception's class name — itself a safe, stable category.
    """

    if _is_storage_backend_error(exc):
        name = type(exc).__name__
        return "storage timeout" if "Timeout" in name else "storage error"
    return type(exc).__name__


@dataclass(frozen=True)
class ActionResult:
    """The classified outcome of one :class:`ExecuteScheduleAction` call.

    ``community_id`` is the scope of the acted-on server (``None`` only when the
    server has vanished), carried so the runner can scope the audit entry without
    re-loading the row.
    """

    outcome: ScheduleRunOutcome
    detail: str | None
    community_id: CommunityId | None
    # Whether a FAILURE outcome is worth the one-shot backup retry (#2250). False
    # only for a provably deterministic failure (a corrupt working set, or one too
    # large to archive, #3859) whose re-archive can never succeed; True for
    # infra/unexpected faults that may heal.
    retryable: bool = True


@dataclass(frozen=True)
class Deferred:
    """An action :class:`ExecuteScheduleAction` did not attempt, owed at the next tick.

    A backup of a server at rest that a stop still holds for its final snapshot
    (issue #3998): :class:`CreateBackup` refused it under the lifecycle lock, since
    an archive taken then would lack that snapshot. Not an outcome: the runner
    records no run row and does not advance, until the deferral outlasts its
    bound (issue #4047).
    """


# What a backup deferred past the bound is recorded as (issue #4047), named as
# CreateBackup refused it. No community: a skip is not audited.
_SKIPPED_ASSIGNED = ActionResult(ScheduleRunOutcome.SKIPPED, "server_assigned", None)


@dataclass(frozen=True)
class _Ran:
    """An occurrence or backup retry the runner executed, with what its record needs.

    ``schedule`` is the schedule as polled: its ``next_run_at`` is the
    occurrence that ran, which guards the record's advance. ``run_id`` is the id
    of its run row, minted once when it finished, so a record that is retried
    writes no second row (issue #4141). A ``retry`` records without advancing.
    Kept as owed while the record raises (issues #4108, #4140).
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

    Deliberately time-trigger-free: it takes a server + action + the action's
    payload (command line, backup ``only_when_running``), not a
    :class:`Schedule`, so a non-schedule caller (the deferred crash-restart
    policy, #653) can reuse the identical dispatch + precondition + outcome logic.
    It loads the server once to evaluate the precondition and to source the
    community scope the underlying use cases require.
    """

    uow: UnitOfWork
    send_command: SendServerCommand
    start_server: StartServer
    stop_server: StopServer
    restart_server: RestartServer
    create_backup: CreateBackup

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
            # The FK cascade removes a schedule with its server, so a missing
            # server here is a rare race; skip quietly rather than notify.
            return ActionResult(ScheduleRunOutcome.SKIPPED, "server not found", None)
        community_id = server.community_id
        reason = _precondition_skip(server, action, only_when_running=only_when_running)
        if reason is not None:
            return ActionResult(ScheduleRunOutcome.SKIPPED, reason, community_id)
        try:
            await self._dispatch(server, action, command)
        except _SKIP_ERRORS as exc:
            return ActionResult(
                ScheduleRunOutcome.SKIPPED, _skip_detail(exc), community_id
            )
        except ServerError as exc:
            if action is ScheduleAction.BACKUP and isinstance(exc, ServerAssignedError):
                # A server at rest that a stop still holds: whether the runner's
                # read already saw that or a stop landed since, CreateBackup
                # refused it under the lifecycle lock (issue #3998).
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
                # Escaping would leave no run row and no advance, and the
                # occurrence would re-execute every tick (issue #3799).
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
            # An unexpected error (a Storage/OS failure mid-archive, a DB error
            # inside the use case) is still a *failure of this occurrence*: it
            # must produce a run row + audit + notification and let next_run_at
            # advance like any other failure. Letting it escape would bypass the
            # taxonomy and re-execute the occurrence every tick (no tick-level
            # retry exists by design). The traceback is logged here; the recorded
            # detail stays a sanitized category derived from the exception type
            # (#2248) so a storage timeout / backend error is distinguishable on
            # the dashboard without leaking secrets or paths.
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
        """Whether a failed action may still take effect (issues #3660, #3781).

        A backup never: its dispatch is the snapshot, which :class:`CreateBackup`
        awaits before it writes the archive, so whatever the snapshot did, no
        backup exists.

        A start can exactly while its intent stands, whatever the error. Before
        the start command, or on a refusal :class:`StartServer` compensates, the
        intent is reverted and the start will not happen. Once the start command
        is reached, an unreachable Worker, a lost answer (a timeout or a
        disconnect) or a ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED`` refusal leaves
        the intent and assignment standing (issue #3923), and so does a hydrate
        refused ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED`` (issue #3890) or left
        unanswered (issue #3923), and a wait for the Worker's uploads that used
        the hydrate budget (issue #3950). The reconciler re-sends the start once the
        assigned Worker is connected (it skips the row while that Worker is gone).
        The row tells these apart.

        A stop the Worker refused ``BUSY`` can: :class:`StopServer` never reverts
        its intent, so ``desired=stopped`` stands, which the reconciler
        converges (issue #3799).

        A command, stop or restart can otherwise only when the Worker left its
        command unanswered: it did not answer in time (``upload_may_be_live``) or
        its session ended while the command awaited the answer
        (``session_ended_in_flight``). Either way the command may have reached
        the Worker and run, or it may never have left the API: the flags cover a
        command dropped unsent from the outbound queue too, and the API cannot
        tell. A Worker that was not connected at dispatch never ran it, and every
        other answered refusal stays a failure (``COMMAND_DROPPED`` too: see the
        module docstring). Nothing re-sends a refused command or restart (a
        restart commits no intent), and a stop refused for any other reason is an
        attempt that failed, recorded under its cause, though the reconciler
        still converges its intent.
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
            # A command schedule always carries a line (the Schedule entity
            # invariant), so this narrows cleanly for the typed call below.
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
    """One pass of the scheduler loop (issue #1838).

    Not frozen: it owns the in-memory backup-retry map across ticks. A single
    instance is reused for the lifetime of the lifespan loop.
    """

    uow: UnitOfWork
    make_execute: Callable[[], ExecuteScheduleAction]
    send_command: SendServerCommand
    # The warning pass's own unit of work: it runs beside the tick (issue
    # #4531), and a unit of work holds one session at a time.
    warning_uow: UnitOfWork
    calculator: NextRunCalculator
    audit: AuditRecorder
    notifier: ServerNotifier
    clock: Clock
    # How long a backup waits on a server a stop still holds before it is
    # recorded as skipped (issue #4047): the wiring passes
    # reconciler.grace_seconds.
    deferral_bound: dt.timedelta
    history_cap: int = _HISTORY_CAP
    backup_retry_delay: dt.timedelta = _BACKUP_RETRY_DELAY
    # How late a due player warning may still broadcast; the wiring derives it
    # from the loop's tick via effective_warning_grace so a send window can
    # never fall entirely between two healthy ticks.
    warning_grace: dt.timedelta = WARNING_GRACE_FLOOR
    # Retention prune hook (issue #1841): fires after ANY successful
    # backup-action execution — the regular occurrence and the one-shot retry.
    # Optional so callers without retention wiring are unaffected. Isolated: a
    # prune failure never turns the successful backup run into a failure (owner
    # spec), and prune emits nothing on the notification stream.
    prune_backups: PruneScheduledBackups | None = None
    # Per-schedule pending backup retry: its armed instant, and the run id of
    # its skip past a deferral's bound once that skip is decided (issue #4166),
    # until a deferral starts over (issue #4175), else None. In-memory (lost on
    # restart).
    _backup_retry: dict[ScheduleId, tuple[dt.datetime, ScheduleRunId | None]] = field(
        default_factory=dict
    )
    # Per schedule, a due backup retry a held occurrence's skip took, with that
    # skip's run id, while the skip's record raised (issue #4399). The next tick
    # puts the retry back unless a row with that id stands for it.
    _taken_retry: dict[
        ScheduleId, tuple[tuple[dt.datetime, ScheduleRunId | None], ScheduleRunId]
    ] = field(default_factory=dict)
    # Per schedule, the backup a hold defers and when it was first deferred
    # (issue #4047): the occurrence's due instant or the retry's armed one. A
    # deferral of another instant starts over. Dropped once the deferral ends in
    # a run or a recorded skip, or the schedule is gone. In-memory, like
    # _backup_retry: a restart gives a held backup a whole bound again.
    _deferred: dict[ScheduleId, tuple[dt.datetime, dt.datetime]] = field(
        default_factory=dict
    )
    # Per schedule, the occurrence or backup retry that ran but whose record
    # raised (issues #4108, #4140), and when that was last logged at WARNING.
    # Each tick records it again before its poll, and the schedule runs nothing
    # while it is owed. Dropped once the record returns. In-memory, like
    # _backup_retry: a restart runs an owed occurrence once more, and loses an
    # owed retry's record.
    _owed: dict[ScheduleId, tuple[_Ran, dt.datetime]] = field(default_factory=dict)
    # Per schedule, the armed instant of a backup retry whose claim raised
    # (issue #4098): later ticks that fail to claim it log at DEBUG only.
    # Dropped once a claim returns, and with the retry or the schedule.
    _retry_unclaimed: dict[ScheduleId, dt.datetime] = field(default_factory=dict)
    # Schedules currently in a failing state, so a sustained failure notifies once
    # rather than every occurrence (issue #2269). Each maps to the outcome already
    # notified for the incident: a FAILURE or UNKNOWN notifies only when the id is
    # absent, or as the escalation of an UNKNOWN to a FAILURE (issue #3781), then
    # records it; the next SUCCESS clears it and fires one recovery notification.
    # A deleted schedule's entry goes at the next tick's poll at the latest.
    # In-memory — same accepted "lost on api restart" trade as _backup_retry /
    # _warned above (a restart may re-notify one failure).
    _notifying: dict[ScheduleId, ScheduleRunOutcome] = field(default_factory=dict)
    # Schedules whose ``storage low`` skip has been notified (issue #4151): the
    # next one stays silent until the schedule records any other outcome. Kept
    # and dropped like _notifying.
    _skip_notified: set[ScheduleId] = field(default_factory=set)
    # Warnings already sent this process, keyed by (schedule, occurrence, offset):
    # each step fires once (issue #1839). In-memory — a restart may re-send a step
    # still within its grace window at most once. Pruned as occurrences pass.
    _warned: set[tuple[ScheduleId, dt.datetime, int]] = field(default_factory=set)
    # When the previous tick began; used to exempt listing-time-stale occurrences
    # that became due after the previous tick started (#1947).
    _last_tick_at: dt.datetime | None = field(default=None, repr=False)
    # Serializes bookkeeping writes (_record, _advance, _prune_after_backup) so
    # concurrent server-group tasks do not interleave UoW sessions.
    _bookkeeping_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def tick(self) -> None:
        now = self.clock.now()
        prev_tick_at = self._last_tick_at
        self._last_tick_at = now
        # First the records earlier ticks owe (issue #4108): one that commits
        # advances its schedule from when it ran, so the poll below lists it
        # again only for an occurrence that came due meanwhile.
        for ran, warned_at in list(self._owed.values()):
            await self._record_owed(ran, warned_at)
        for schedule_id in list(self._taken_retry):
            await self._settle_taken_retry(schedule_id)
        async with self.uow:
            due = await self.uow.schedules.list_due(now)
            # A schedule deleted between ticks never reaches the claim or the record
            # that forget it, so look up each one still notifying (of failures or
            # of a low store) or deferred: the due poll lists only the due ones,
            # and a failing schedule outlives the ticks between its occurrences
            # (issue #3799), as a held one does its deferral (issue #4047). Only
            # that state goes: a pending backup retry still reaches its claim,
            # which logs the delete.
            gone = [
                schedule_id
                for schedule_id in {
                    *self._notifying,
                    *self._deferred,
                    *self._skip_notified,
                }
                if await self.uow.schedules.get_ref(schedule_id) is None
            ]
            # Commit the poll transaction: list_due may have quarantined a corrupt
            # row (disabled it), and without this commit that write would roll back
            # and respool every tick (issue #2150). A read-only poll commits nothing.
            await self.uow.commit()
        for schedule_id in gone:
            self._notifying.pop(schedule_id, None)
            self._deferred.pop(schedule_id, None)
            self._skip_notified.discard(schedule_id)
        handled: set[ScheduleId] = set()

        # Group due schedules by server so same-server schedules stay serial,
        # while different servers run concurrently under a bounded semaphore.
        by_server: dict[ServerId, list[Schedule]] = defaultdict(list)
        for schedule in due:
            handled.add(schedule.id)
            if schedule.id in self._owed:
                # It ran already: only its record is retried, never the run.
                continue
            by_server[schedule.server_id].append(schedule)
        # Within one server, a command or backup runs before a start, stop or
        # restart (issue #4806): each of those returns with the server starting
        # or stopped, where a command or backup behind it may be skipped. The
        # sort is stable, so each rank keeps the poll's (next_run_at, id) order.
        lifecycle = (ScheduleAction.START, ScheduleAction.STOP, ScheduleAction.RESTART)
        for group in by_server.values():
            group.sort(key=lambda schedule: schedule.action in lifecycle)

        sem = asyncio.Semaphore(_MAX_CONCURRENT_RUNS)

        async def _run_server_group(schedules: list[Schedule]) -> None:
            async with sem:
                for schedule in schedules:
                    try:
                        await self._run_due(schedule, now, prev_tick_at)
                    except Exception:  # noqa: BLE001 - one schedule must not stop the tick
                        _LOG.exception(
                            "schedule %s failed this tick; continuing",
                            schedule.id.value,
                        )

        await asyncio.gather(
            *(_run_server_group(group) for group in by_server.values())
        )

        # Fire any pending backup retry that has come due and was not already
        # superseded by a scheduled occurrence handled above.
        for schedule_id, (retry_at, skip_id) in list(self._backup_retry.items()):
            if schedule_id in handled or schedule_id in self._owed or retry_at > now:
                continue
            try:
                await self._run_retry(schedule_id, retry_at, skip_id)
            except Exception:  # noqa: BLE001 - one schedule must not stop the tick
                _LOG.exception(
                    "schedule %s retry failed; continuing", schedule_id.value
                )
        # Drop the sent-state of the occurrences this tick has handled, so it
        # stays bounded. Here rather than in the warning pass, which runs beside
        # the tick (issue #4531): pruned there, an occurrence still waiting for
        # its run would read its sent steps as missed.
        self._warned = {key for key in self._warned if key[1] > now}

    async def _run_due(
        self,
        schedule: Schedule,
        now: dt.datetime,
        prev_tick_at: dt.datetime | None,
    ) -> None:
        if schedule.action is not ScheduleAction.BACKUP and self._is_stale(
            schedule, now, prev_tick_at
        ):
            # A stale non-backup occurrence does not fire late (module docstring):
            # record a SKIPPED run row and advance past now with no last_run_at
            # change.
            stale_now = self.clock.now()
            lateness = now - schedule.next_run_at if schedule.next_run_at else None
            _LOG.warning(
                "schedule %s: %s occurrence due %s is %s late; skipping",
                schedule.id.value,
                schedule.action.value,
                schedule.next_run_at,
                lateness,
            )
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
        # A warning step still unsent now can never fire (a warning broadcasts
        # only strictly before its occurrence): its window fell between two
        # coarse ticks, a restart lost the sent-state, or the step was held
        # while its server stayed mid-transition up to the occurrence, before
        # its grace ran out (issue #4551). Best-effort means observable — name
        # each such step before the action runs.
        occurrence = schedule.next_run_at
        if occurrence is not None:
            for step in schedule.warning_steps:
                if (schedule.id, occurrence, step.offset_minutes) not in self._warned:
                    self._log_missed_step(schedule, step)
        result, started_at, finished_at = await self._execute(schedule)
        gave_up = False
        if isinstance(result, Deferred):
            assert occurrence is not None  # list_due predicate guarantees non-None
            if not self._deferral_outlived(
                schedule, occurrence, finished_at, "occurrence"
            ):
                return
            gave_up = True
            result = _SKIPPED_ASSIGNED
        else:
            # The hold, if there was one, has ended.
            self._deferred.pop(schedule.id, None)
        ran = _Ran(schedule, result, started_at, finished_at, ScheduleRunId.new())
        taken = None
        if gave_up:
            # One skipped run stands for the backup the schedule owes: a retry
            # already due would meet the same hold. One not yet due keeps its
            # own time (issue #4047). Taken before the record, which can raise
            # although its COMMIT applied and advanced the occurrence (issue
            # #4175).
            pending = self._backup_retry.get(schedule.id)
            if pending is not None and pending[0] <= now:
                taken = self._backup_retry.pop(schedule.id)
                self._retry_unclaimed.pop(schedule.id, None)
        try:
            recorded = await self._settle(ran)
        except Exception:
            if not gave_up:
                # A precondition skip is owed too, so it is recorded as decided.
                # A skip past the bound attempted nothing, so it runs again.
                self._owe(ran)
            elif taken is not None:
                # Whether the skip's row stands for the retry is unknown until
                # the next tick looks it up (issue #4399).
                self._taken_retry[schedule.id] = (taken, ran.run_id)
            raise
        if gave_up:
            self._end_deferral(schedule, "occurrence", recorded=recorded)

    async def _settle_taken_retry(self, schedule_id: ScheduleId) -> None:
        """Put back a due retry a skip took, unless the skip's row stands for it.

        The skip's record raised, so whether its COMMIT applied is unknown
        (issue #4399). Its row exists only when it did: the retry stays gone.
        Otherwise the retry is pending again, and a tick that decides the same
        skip takes it again. A lookup that raises leaves it to the next tick.
        """

        retry, skip_id = self._taken_retry[schedule_id]
        try:
            async with self.uow:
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

    async def _settle(self, ran: _Ran) -> bool:
        """Record and advance an occurrence that ran, then arm its retry and prune.

        A backup retry is only recorded and pruned after: it is a catch-up for
        the failed occurrence, not a new occurrence, and it fires at most once.
        Returns :meth:`_record`'s answer. A record that raises propagates, with
        nothing else done.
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
        async with self._bookkeeping_lock:
            await self._prune_after_backup(schedule, ran.result)
        return recorded

    def _owe(self, ran: _Ran) -> None:
        """Keep a run whose record raised owed, for later ticks to record.

        It ran, and a second run would repeat it (a backup as one more
        archive): only the record is retried (issues #4108, #4140).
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

        With the outcome and times of that run (issues #4108, #4140). A record
        that raises again leaves it owed, logged at WARNING at most once per
        :data:`_OWED_WARNING_INTERVAL` since ``warned_at``, and at DEBUG on the
        ticks between: an outage is logged by the poll each tick, but a record
        that keeps failing while the poll works holds the schedule until a
        restart.
        """

        schedule = ran.schedule
        try:
            recorded = await self._settle(ran)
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
        # Dropped on any return: a schedule deleted since has nothing left to
        # record on, and _record said so.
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
            schedule = await self._claim(schedule_id, "backup retry")
        except Exception:  # noqa: BLE001 - a claim that raises attempted nothing
            # Nothing was attempted, so the retry stays armed for the next tick
            # (issue #4098): canonically, the database is still down. Only its
            # first failing tick warns; the poll logs an outage every tick.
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
        # _execute raises only before the dispatch, canonically when its first
        # server read meets a database that is down: nothing was attempted, so
        # the retry stays armed for the next tick.
        result, started_at, finished_at = await self._execute(schedule)
        gave_up = False
        if isinstance(result, Deferred):
            if not self._deferral_outlived(schedule, retry_at, finished_at, "retry"):
                # Not spent: nothing was attempted (issue #3998). A deferral
                # within its bound has decided no skip, so the id of one decided
                # before it started over is dropped (issue #4175).
                self._backup_retry[schedule_id] = (retry_at, None)
                return
            gave_up = True
            result = _SKIPPED_ASSIGNED
            # Armed until the skipped run is recorded: a record that fails
            # leaves it to the next tick, still past the bound. The skip keeps
            # the id it got first while its deferral stands, so a record whose
            # COMMIT applied although it raised leaves the one row (issue #4166).
            run_id = ScheduleRunId.new() if skip_id is None else skip_id
            self._backup_retry[schedule_id] = (retry_at, run_id)
        else:
            # One-shot: the single retry is spent once it ran, REGARDLESS of its
            # outcome (even a skip on a transitional server consumes it) — the
            # next regular occurrence takes over. A retry-of-the-retry chain is
            # exactly the unbounded tail the owner-confirmed "retry once" bound
            # excludes.
            self._backup_retry.pop(schedule_id, None)
            # The hold, if there was one, has ended.
            self._deferred.pop(schedule_id, None)
            run_id = ScheduleRunId.new()
        # The retry records (and notifies on failure) but never moves next_run_at:
        # it is a catch-up for the failed occurrence, not a new occurrence.
        ran = _Ran(schedule, result, started_at, finished_at, run_id, retry=True)
        try:
            recorded = await self._settle(ran)
        except Exception:
            if not gave_up:
                # Spent above, so only its record is retried (issue #4140).
                self._owe(ran)
            raise
        if gave_up:
            self._backup_retry.pop(schedule_id, None)
            self._end_deferral(schedule, "retry", recorded=recorded)

    def _deferral_outlived(
        self, schedule: Schedule, owed: dt.datetime, now: dt.datetime, what: str
    ) -> bool:
        """Note a deferred backup; whether it has been deferred past the bound.

        ``owed`` is the instant the deferred backup was due. Its first deferral
        is logged once at INFO, and each later tick only checks the bound, so a
        long hold costs two log lines rather than one a tick (issue #4047). Past
        the bound the caller records the backup as skipped, then ends the
        deferral with :meth:`_end_deferral`; a record that fails leaves it to
        the next tick, still past the bound.
        """

        deferred = self._deferred.get(schedule.id)
        if deferred is None or deferred[0] != owed:
            self._deferred[schedule.id] = (owed, now)
            _LOG.info(
                "schedule %s: server %s is at rest but still assigned to a "
                "Worker; backup %s deferred until it is released, for at most %s",
                schedule.id.value,
                schedule.server_id.value,
                what,
                self.deferral_bound,
            )
            return False
        return now - deferred[1] > self.deferral_bound

    def _end_deferral(self, schedule: Schedule, what: str, *, recorded: bool) -> None:
        """Forget a deferral given up past the bound (issue #4047).

        ``recorded`` is :meth:`_record`'s answer: ``False`` when the schedule
        was deleted, so no skipped run stands for the backup.
        """

        self._deferred.pop(schedule.id, None)
        _LOG.warning(
            "schedule %s: server %s is still assigned to a Worker after %s; "
            "backup %s %s",
            schedule.id.value,
            schedule.server_id.value,
            self.deferral_bound,
            what,
            "recorded as skipped (server_assigned)"
            if recorded
            else "given up; the schedule was deleted, so no run was recorded",
        )

    async def _claim(self, schedule_id: ScheduleId, what: str) -> Schedule | None:
        """Re-read the schedule under its row lock just before dispatching it.

        Returns its current state, or ``None`` — logged once at INFO — when it
        was deleted since the poll. The lock is released when the read's
        transaction ends; it only makes the read wait for a delete or edit
        still in flight (module docstring).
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

    async def _prune_after_backup(
        self, schedule: Schedule, result: ActionResult
    ) -> None:
        """Prune per the retention policy after a successful backup run (#1841).

        Fires only for a ``backup`` action that succeeded (never on a skip or
        failure — nothing new was archived). Isolated: a prune error is logged
        and swallowed so it cannot turn the successful backup run into a
        failure, and nothing is emitted on the notification stream for prune
        (owner spec: notifications are for run failures only). What was pruned
        is logged and audited inside :class:`PruneScheduledBackups`.
        """

        if (
            self.prune_backups is None
            or schedule.action is not ScheduleAction.BACKUP
            or result.outcome is not ScheduleRunOutcome.SUCCESS
            or result.community_id is None
        ):
            return
        try:
            await self.prune_backups(
                community_id=result.community_id, server_id=schedule.server_id
            )
        except Exception:  # noqa: BLE001 - prune must not fail the backup run
            _LOG.exception(
                "retention prune after schedule %s failed; continuing",
                schedule.id.value,
            )

    async def send_warnings(self) -> None:
        """Broadcast due player warnings for still-upcoming stop/restart runs (#1839).

        The look-ahead sibling of the due poll: for each enabled stop/restart
        schedule whose occurrence T is ahead but within the maximum warning
        offset, broadcast every step whose warn instant (``T - offset``) has just
        arrived, as the fixed ``say <message>`` form through
        :class:`SendServerCommand`. Best-effort — an offline server or a failed
        dispatch is logged and skipped, never a run row and never touching the
        occurrence at T; a server mid-transition holds the step for a later pass
        within the grace (issue #4551). The in-memory sent-state fires each step
        once; the tick prunes the entries of the occurrences it has handled.

        The schedule loop runs it in a task of its own, beside :meth:`tick`, on
        its own clock read (issue #4531): an action that runs for minutes on any
        server neither delays another server's warning nor lets its send window
        pass.
        """

        now = self.clock.now()
        until = now + dt.timedelta(minutes=MAX_WARNING_OFFSET_MINUTES)
        async with self.warning_uow:
            candidates = await self.warning_uow.schedules.list_warning_candidates(
                now, until
            )
            # Commit the poll transaction so a corrupt row quarantined by the
            # look-ahead is persisted rather than rolled back (issue #2150).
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
                # The whole send window passed unsent — the schedule was created
                # or enabled after the warn instant, the runner was down across
                # the window, or the server stayed mid-transition through it.
                # Consume the step and log once: best-effort means observable,
                # and a warning never broadcasts this late.
                self._warned.add(key)
                self._log_missed_step(schedule, step)
                continue
            due.append(step)
        if not due:
            return
        async with self.warning_uow:
            server = await self.warning_uow.servers.get_by_id(schedule.server_id)
        if server is not None and not _is_running(server) and not server.is_at_rest():
            # Mid-transition (another schedule's restart of the server in flight,
            # say): leave the steps pending, so a later pass sends them once the
            # server runs again, or the grace check above consumes them (#4551).
            _LOG.debug(
                "schedule %s warnings held: server transitional", schedule.id.value
            )
            return
        # Consume each due step up front (whether it broadcasts or is skipped) so a
        # server at rest or a failed dispatch is never retried — a warning that
        # missed its moment is worthless.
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
                # Offline/refused between the pre-check and dispatch: log and move
                # on — a warning never fails the run it heralds.
                _LOG.info("schedule %s warning skipped: %r", schedule.id.value, exc)

    def _log_missed_step(self, schedule: Schedule, step: WarningStep) -> None:
        _LOG.warning(
            "schedule %s: %d-minute warning missed its send window; not sent",
            schedule.id.value,
            step.offset_minutes,
        )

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

        Returns whether the run was recorded: ``False`` when the schedule was
        deleted before the record could lock its row (module docstring). The
        audit and notification still go out — the action did run. They go out
        only after the record returns, so a record retried after it raised
        emits them once, even when its COMMIT had applied and the retry inserts
        no row (issue #4141).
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
            # A success that ends a run of failures clears the notifying state and
            # fires exactly one recovery notification (issue #2269).
            if self._notifying.pop(schedule.id, None) is not None:
                self.notifier.notify(
                    server_id=schedule.server_id,
                    kind=_NOTIFY_KIND_RECOVERED,
                    action=schedule.action,
                    detail=result.detail or "",
                )
        elif result.outcome in (ScheduleRunOutcome.FAILURE, ScheduleRunOutcome.UNKNOWN):
            await self._audit(schedule, result.community_id, Outcome.ERROR)
            # State-transition suppression (issue #2269): notify only on the
            # failing edge; sustained failures record run rows every occurrence
            # (above) but emit a single toast until the schedule recovers. An
            # unknown outcome is on the same edge, but its notice carries the
            # outcome, so a UI does not say the action failed: it may have run
            # (issue #3660). A failure after an unknown is an escalation and
            # notifies once more; an unknown after a failure is not, and stays
            # silent (issue #3781).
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
        # A ``storage low`` skip notifies on its edge (issue #4151); any other
        # outcome re-arms it.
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
        # Staged inside _record's transaction, so the run row and the advance
        # commit together. ``after`` is when the run finished, not the tick
        # start: after a long execution the next occurrence must be strictly in
        # the future of the run, or a slow run could land next_run_at already in
        # the past. Not the commit instant either: a record owed since an
        # earlier tick (issue #4108) advances as if it had committed then, so an
        # occurrence that came due meanwhile is polled next, under the
        # missed-run rule (module docstring). The write goes through the narrow
        # bookkeeping UPDATE (guarded WHERE enabled AND next_run_at =
        # fired_occurrence) so a concurrent CRUD edit that changed the cadence
        # is never clobbered and a concurrently disabled schedule stays
        # disabled — 0 rows matched is the silent-skip contract.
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
        # SKIPPED, UNKNOWN, or a non-retryable (deterministic) FAILURE such as a
        # corrupt working set (#2250): leave any pending retry untouched — a skip is
        # not a fresh failure, an unknown outcome may still have run so a retry
        # could repeat it (#3660), and a deterministic failure's re-archive can
        # never succeed.

    def _is_stale(
        self,
        schedule: Schedule,
        now: dt.datetime,
        prev_tick_at: dt.datetime | None,
    ) -> bool:
        """Whether the due occurrence is too old to still execute (non-backup).

        An occurrence that became due after ``prev_tick_at`` is being listed at
        the earliest possible tick; its lateness is self-inflicted by a
        long-running sibling, not an outage, so it is never considered stale
        (#1947).
        """

        if schedule.next_run_at is None:
            return False
        if now - schedule.next_run_at <= LATE_RUN_GRACE:
            return False
        # If the occurrence became due after the previous tick began, its
        # lateness is entirely caused by this tick's own execution time — the
        # schedule had no earlier opportunity to run.
        if prev_tick_at is not None and schedule.next_run_at > prev_tick_at:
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
