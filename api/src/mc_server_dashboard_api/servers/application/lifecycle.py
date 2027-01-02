"""Server lifecycle use cases: start, stop, restart, RCON (FR-SRV-2/5).

These run after the route's authorization dependency has admitted the caller. They
coordinate the authoritative ``server`` record (desired state + assigned Worker)
with the fleet through the :class:`ControlPlane` seam (placement, command
dispatch, placement-load tracking).

Consistency model: *dispatch after commit; compensate on a failed start only*.
The DB write (desired state, assignment) and the control-plane dispatch cannot be
one atomic unit: the dispatch crosses a network to a separate process, and a
rollback could not undo a command the Worker already applied. So the intent is
committed first, then dispatched (CONTROL_PLANE.md Section 4.2; the API's desired
state is authoritative, Section 4.4).

Compensation is **start-scoped**. Where a failed start would otherwise leave
``desired=running`` for a server that demonstrably did not start, ``StartServer``
reverts the committed write (``_compensate`` / ``_unassign``). ``StopServer`` and
``RestartServer`` deliberately do NOT compensate: the committed intent stays and
the reconciler converges it (see each class docstring).

Stale-intent window: if the process crashes (or the request is cancelled) between
the commit and the dispatch, the intent is durable but the command was never sent.
There is no in-line retry; the reconciler replays the intent (``reconciler.py``).

A placement or jar provisioning that fails does so before the commit, so there is
nothing to undo. Once the intent is committed, ``__call__`` compensates for a failure
that rules out an instance on the assigned Worker: a pre-dispatch failure where the
start command demonstrably never reached the Worker (a failing skip-hydrate
generation read, a failed hydrate, a failed re-read before the send, or a hydrate the
Worker was not connected for), or a post-dispatch explicit refusal that definitively
did not start (such as ``PORT_CONFLICT``, ``IMAGE_MISSING``, ``DRIVER_UNAVAILABLE`` or
``INTERNAL``). These do NOT compensate:

- a timeout or lost response AFTER the start was sent: the command MAY have been
  applied;
- a start answered ``BUSY`` (another mutating command is in flight, or a failed-stop
  orphan the Worker is still converging holds the id), ``UNAVAILABLE`` (a container
  the driver could not end may run) or ``EXPIRED`` (the start waited, perhaps behind
  a restart of the server);
- a start or hydrate answered ``INVALID_STATE``: an instance is already live there;
- a hydrate refused ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED``, or left unanswered: that
  does not rule out an instance there;
- a wait for the Worker's snapshot uploads that ran out before the hydrate was sent
  (``SnapshotUploadInFlightError``): the start is retried on that Worker;
- an intent another write withdrew before the start was sent
  (``LifecycleTransitionConflictError``): that write owns the row.

Start dispatch is hydrate-then-start (FR-DATA-4). After the intent commits,
``StartServer`` first drives the Worker to pull the authoritative working set from
Storage (a server with no published working set and no resolved JAR in the pool
is a 204: the Worker unpacks nothing, leaves the rest of its working dir as it is
and records generation 0), then dispatches the launch. The launch carries a
conventional ``server.jar`` relpath and the server's recorded MC version (FR-EXE-5:
the Worker picks the Java runtime).

Assignment stickiness after dispatch (the orphan-placement invariant). ONCE A START
COMMAND HAS BEEN SENT FOR A SERVER, THE RECONCILER NEVER PLACES IT ON A DIFFERENT
WORKER until the assignment is cleared by an authoritative path, a stop's release
(a Worker disconnect does not clear it). The Worker's double-start guard is
per-process, so reverting a possibly-started or definitely-running server, and
letting a later start place it elsewhere, would spawn a second live instance. Both
the normal start (``__call__``) and the reconciler's ``place_and_start`` therefore
distinguish WHERE a launch failed. A post-dispatch timeout/lost-response
``WorkerUnavailableError`` keeps the assignment and ``desired=running``, so the next
reconcile tick redispatches to the SAME Worker, where an ``INVALID_STATE`` resolves
the lost-response case as already running. An ``INVALID_STATE`` outcome of the start
itself is the same case observed synchronously, and also records observed=running.

A hydrate the placed Worker refuses ``INVALID_STATE`` proves an instance already
live on that Worker, one the row did not name, which placement cannot see. Both
``__call__`` and ``place_and_start`` keep the assignment and record
observed=running. In the same transaction they owe the group-managed player files
again: the start regenerated them into the store, but the instance runs its own
working set, and its snapshots publish that set's files over the store.
``place_and_start`` then returns, as nothing failed; ``__call__`` answers
``InvalidLifecycleTransitionError``, since its start launched nothing and the
instance may run an older working set than the store's. Both write a
``server:adopt_instance`` audit row, since that working set may be published over a
restore or file edit made before the start.

A hydrate refused ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED`` proves no instance, but it
does not rule one out on that Worker (``_HYDRATE_REFUSALS_KEEPING_THE_WORKER``). Both
``__call__`` and ``place_and_start`` keep the assignment, record observed=unknown,
and raise the refusal, so the reconciler retries the start on that same Worker. A
hydrate that got no answer, because it timed out or the Worker's session ended
while it waited, is kept the same way: the lost answer may have been any of these,
or ``INVALID_STATE``.

A kept Worker has not hydrated the server, and its scratch may be a leftover older
than the store. The placement's commit sets the row's ``awaiting_hydrate``, as
does a ``redispatch_start`` that hydrates its Worker, and ``_launch`` clears it only
once the Worker holds the store's working set, and only for its own placement.
While it is set, nothing publishes a snapshot from that Worker: the periodic tick
skips the row, ``_final_snapshot`` takes none and lets the stop release, and the
data plane refuses every publish from the Worker. A ``running`` report from the
Worker clears it too, since that instance's working set is what its snapshots
capture from then on. A write of ``running`` that clears the mark, that report's or
the convergence of an ``INVALID_STATE`` answer, records the instance's adoption as
a ``server:adopt_instance`` audit row (``adoption_event``).

A live instance is the ONLY meaning of ``INVALID_STATE`` on a start or a hydrate,
which is what makes every convergence to observed=running sound. A pending
failed-stop orphan, which may be dead, is answered ``BUSY`` instead: retry, do not
converge.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import uuid
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field

from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.operations import (
    SERVER_ADOPT_INSTANCE,
    TARGET_SERVER,
)
from mc_server_dashboard_api.audit.domain.recorder import (
    AuditRecorder,
    NullAuditRecorder,
)
from mc_server_dashboard_api.servers.application.command_dispatch import (
    FAILED_STOP_ORPHAN_REASON,
)
from mc_server_dashboard_api.servers.application.command_dispatch import (
    dispatch_failure as _dispatch_failure,
)
from mc_server_dashboard_api.servers.application.final_snapshot_session_ends import (
    FinalSnapshotSessionEnds,
)
from mc_server_dashboard_api.servers.application.groups import (
    OwedGroupFiles,
    drop_published_group_files,
    regenerate_pending_group_files,
    render_pending_group_files,
)
from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.nothing_held import NothingHeld
from mc_server_dashboard_api.servers.application.platform_properties import (
    read_assigned_resource_pack,
)
from mc_server_dashboard_api.servers.application.start_intent_lock import (
    StartIntentLock,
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
from mc_server_dashboard_api.servers.application.unfinished import (
    FinishOwedSteps,
    Unfinished,
    finish_owed_steps,
    unfinished,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import (
    BedrockTunnelSync,
    NullBedrockTunnelSync,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.committed_resources import (
    committed_resources_by_worker,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    MAX_CONSOLE_LINE_BYTES,
    CommandOutcome,
    CommandStatus,
    ControlPlane,
    HeldServerWorkerNotConnectedError,
    NoWorkerState,
    PinnedWorkerState,
    TransferFailureReason,
    UnavailableWorkerState,
    WorkerUnavailableError,
    console_line_bytes,
)
from mc_server_dashboard_api.servers.domain.cpu_allocation import (
    cpu_allocation_from_config,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    EulaNotAcceptedError,
    FinalSnapshotRefusedError,
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
    NoEligibleWorkerError,
    PinnedWorkerUnavailableError,
    ServerCreationIncompleteError,
    ServerFileNotFoundError,
    ServerNotRunningError,
    ServerPartlyDeletedError,
    SnapshotUploadInFlightError,
    WorkerNotYetReconnectedError,
    WorkingSetSeedFailedError,
    WorkingSetTornError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.groups import (
    GroupKind,
    PendingGroupSync,
    UnpublishedGroupFile,
)
from mc_server_dashboard_api.servers.domain.jar_provisioner import (
    JarProvisioner,
    ProvisionedJar,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.memory_limit import (
    effective_memory_limit_mb,
    memory_limit_from_config,
)
from mc_server_dashboard_api.servers.domain.server_properties import (
    eula_accepted,
    new_rcon_password,
    start_properties_seed,
)
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
    StoreStamp,
    may_skip_hydrate,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    FINAL_SNAPSHOT_SESSION_ENDED,
    JAR_DELIVERED_CONFIG_FIELD,
    JAR_KEY_CONFIG_FIELD,
    JAR_SOURCE_CONFIG_FIELD,
    CommunityId,
    DesiredState,
    FinalSnapshotFailure,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    WorkerId,
    WorkingSetCondition,
    WorkingSetConditionReason,
)

_LOG = logging.getLogger(__name__)

# The conventional JAR path inside a hydrated working set, which the Worker
# launches.
_DEFAULT_JAR_RELPATH = "server.jar"

# The phrase identifying a Worker refusal whose reason is "I hold no working set
# for this id" inside its SERVER_NOT_FOUND message. The code alone must not
# discriminate: any other SERVER_NOT_FOUND of a snapshot must keep the loud
# final-snapshot ERROR. The Worker emits the phrase in ``snapshotBody``'s stopped-id
# refusal and ``launchReserved``'s guard
# (worker/internal/application/instancemanager/instancemanager.go). Both messages
# are declared in proto/contract/command_error_contract.json ("messages"), and
# tests on both sides pin them and this constant to that file. It also covers a
# scratch that exists but was emptied in place.
_WORKING_SET_ABSENT_MARKER = "working dir absent"

# The 409 body reason for a RESTART the Worker refused on its relaunch because the
# id's working set is not on its disk. It is not in ``_SANITIZED_REASONS``: that map
# is keyed by status alone, and this refusal is told from a plain
# ``SERVER_NOT_FOUND`` by the message phrase. Distinct from "not running" on
# purpose: the server is down because this restart's own stop put it down.
_WORKING_SET_ABSENT_REASON = "working_set_absent"

# The hydrate refusals after which an instance of the server may still run on the
# Worker that refused, though the server's record does not name it. Placement
# cannot see such an instance, so a start or placement that gave the Worker back
# would let the next one start the same world on a second host. Each is answered
# before the Worker could rule an instance out, which only an answer given after
# both ``reserve()`` and its leftover check passed does:
#
# * ``BUSY``: ``reserve()`` found another command's reservation for the server (a
#   start or a stop may be in flight) or a failed-stop orphan, whose process may
#   still be alive.
# * ``UNAVAILABLE``: a container of the server the Worker does not track may be
#   running against its working set; it could not be ended, or the daemon could
#   not say.
# * ``EXPIRED``: the session answered before the hydrate reached the Worker's
#   checks at all. It waited past its budget, behind the Worker-wide cap or behind
#   another command for this server.
#
# ``INVALID_STATE`` (a live instance) has its own arm. Every other answer gives
# the Worker back: ``TRANSFER_FAILED`` comes after both checks passed, with the id
# held through the transfer. ``WORKING_SET_TORN`` comes after ``reserve()``, and
# over a recorded verdict before the leftover check, but the start also marks the
# row torn (``_hold_torn_working_set``), so no start of the server is sent to any
# Worker until the mark is cleared. The rest are not reachable on a hydrate this
# API sends (CONTROL_PLANE.md Section 5).
_HYDRATE_REFUSALS_KEEPING_THE_WORKER = frozenset(
    {CommandStatus.BUSY, CommandStatus.UNAVAILABLE, CommandStatus.EXPIRED}
)

# The hydrate answers that leave the Worker's working set as it was: the Worker
# refused the hydrate before the pull, or never ran it. A failed transfer is not
# one of them by its code: the Worker can report it after its swap renamed the new
# tree in. It says which in the outcome's ``swap_began``, and only a ``False`` there
# says the swap never began. ``WORKING_SET_TORN`` is refused before any transfer.
_HYDRATE_REFUSALS_BEFORE_THE_SWAP = _HYDRATE_REFUSALS_KEEPING_THE_WORKER | {
    CommandStatus.INVALID_STATE,
    CommandStatus.WORKING_SET_TORN,
}

# The final-snapshot refusals that keep the Worker assigned, each with the refusal
# the row records. The Worker answers both before it packs anything, so nothing of
# that snapshot is in flight, and neither says the working set is gone:
#
# * ``BUSY``: another command holds the id's reservation, or a failed-stop orphan
#   the Worker is still converging does. The id frees once that settles.
# * ``UNAVAILABLE``: a container of the server the Worker does not track may be
#   writing the working set (a leftover the final snapshot could not end), or the
#   daemon could not say.
#
# Releasing on either would let the next start place the server on another
# Worker, or an at-rest write advance the store, and the progression the
# snapshot still owes would be lost. Every other answer releases: at once when the
# snapshot published or found no working set, and otherwise once the data plane
# commits no upload of the server from that Worker. Holding on a failure such as a
# storage outage would refuse a same-Worker start that loses nothing.
_FINAL_SNAPSHOT_REFUSALS_KEEPING_THE_WORKER = {
    CommandStatus.BUSY: FinalSnapshotRefusal.BUSY,
    CommandStatus.UNAVAILABLE: FinalSnapshotRefusal.UNAVAILABLE,
}

# The two reasons of a ``FinalSnapshotFailure`` that no Worker answered; every
# other one is the ``CommandStatus`` the Worker did.
_FINAL_SNAPSHOT_NOT_SENT = "not_sent"
_FINAL_SNAPSHOT_NOT_CONNECTED = UnavailableWorkerState.NOT_CONNECTED.value

# How many final snapshots in a row of one hold meet a session end before the
# row records it (``FINAL_SNAPSHOT_SESSION_ENDED``). The first is usually the
# operator's stop, so the next two are the reconciler's retries.
_SESSION_ENDS_RECORDED_AT = 3


def is_working_set_absent_refusal(outcome: CommandOutcome) -> bool:
    """Whether an outcome is the Worker's "I hold no working set for this id" refusal.

    True exactly for the two Worker sites that answer SERVER_NOT_FOUND with the
    pinned phrase, both meaning the id's working set is not held at the scratch
    root, or was emptied in place:

    * a stopped-id SnapshotTrigger with nothing to capture: the Worker already
      removed the scratch after a PUBLISHED snapshot of the set at rest (a
      duplicate dispatch whose original result was lost, or a periodic capture of
      a crashed server, not a data-loss event), or the scratch exists but holds no
      content;
    * ``launchReserved``'s guard, which serves TWO kinds because every launch goes
      through it. On a StartServer the API sent WITHOUT a preceding hydrate it is
      the launch-time floor under the held-working-set inventory. On a
      RestartServer it is the RELAUNCH, refused once the restart's own stop
      confirmed: the server is left down for the reconciler, whose
      ``redispatch_start`` meets the same guard and replays the start with a
      hydrate.

    The readings do not collide: a caller matches it on the outcome of the kind it
    dispatched, and no kind emits the phrase for any other reason.

    Public because the periodic snapshot scheduler reads the same refusal to mean
    "nothing left to capture".
    """

    return (
        outcome.status is CommandStatus.SERVER_NOT_FOUND
        and _WORKING_SET_ABSENT_MARKER in outcome.message
    )


async def record_corrupt_working_set(
    uow: UnitOfWork, server: Server, outcome: CommandOutcome
) -> None:
    """Record a snapshot the Worker refused over corrupt region files.

    The server's page shows it until a publish commits. Public because the
    periodic snapshot scheduler records the same answer.
    """

    if outcome.transfer_failure_reason is not TransferFailureReason.WORKING_SET_CORRUPT:
        return
    async with uow:
        await uow.servers.set_working_set_condition(
            server.community_id,
            server.id,
            WorkingSetCondition(reason=WorkingSetConditionReason.CORRUPT),
        )
        await uow.commit()


async def _hold_torn_working_set(
    uow: UnitOfWork, server_id: ServerId, worker_id: WorkerId, outcome: CommandOutcome
) -> None:
    """Mark the server when its Worker refused over a set it knows is torn.

    ``WORKING_SET_TORN`` answers a hydrate or a launch the Worker refused because
    the set it holds is torn: it keeps the set, which may hold the only copy of
    the world. The row then names that Worker, and no start of the server is
    sent until a platform admin has recovered the set and cleared the mark.

    Its own transaction, and best effort: a failed write is logged and leaves
    the refusal's answer as it is. The Worker refuses the next start placed on
    it in the same way, and reports the set at its next registration, and
    either marks the row again.
    """

    if outcome.status is not CommandStatus.WORKING_SET_TORN:
        return
    try:
        async with uow:
            marked = await uow.servers.mark_working_set_torn(server_id, worker_id)
            await uow.commit()
    except Exception:
        _LOG.warning(
            "worker %s refused server %s over a torn working set, and the mark "
            "that holds the server could not be written",
            worker_id.value,
            server_id.value,
            exc_info=True,
        )
        return
    if marked:
        _LOG.warning(
            "worker %s holds the working set of server %s torn; no start of the "
            "server is sent until a platform admin recovers the set and clears "
            "the mark (STORAGE.md Section 4.7, issue #3204)",
            worker_id.value,
            server_id.value,
        )


def _unanswered_hydrate(exc: Exception) -> bool:
    """Whether a start's hydrate reached the Worker and got no answer.

    It timed out, or the Worker's session ended while it waited. Either way the
    Worker may have answered that an instance of the server runs there, so the
    start keeps it, as for a hydrate refused BUSY. A hydrate the
    Worker was not connected for, or that this API could not send, was never
    sent, and gives the Worker back.
    """

    return isinstance(exc, WorkerUnavailableError) and (
        exc.upload_may_be_live or exc.session_ended_in_flight
    )


def _final_snapshot_failure(
    worker_id: WorkerId, outcome: CommandOutcome
) -> FinalSnapshotFailure | None:
    """What the release records of a final snapshot's answer.

    ``None`` for a published one, and for the Worker's working_set_absent refusal:
    the Worker holds no working set to lose, as ``_log_failed_final_snapshot``
    says.
    """

    if outcome.success or is_working_set_absent_refusal(outcome):
        return None
    return FinalSnapshotFailure(reason=outcome.status.value, worker_id=worker_id)


def _log_failed_final_snapshot(
    server_id: ServerId, outcome: CommandOutcome, *, late_release: str = ""
) -> None:
    """Log a final snapshot that failed, the one line of the event.

    Shared by the result read in time (``_final_snapshot``) and the late one
    (``_clear_assignment_after_late_snapshot``), so the severity follows the
    failure and not when its result arrived. The failure is ERROR: no retry
    follows for a stopped server. The release then records it on the row
    (``final_snapshot_failure``), with the status only: the Worker's own message is
    in this line alone. The one exception is the Worker's working_set_absent
    refusal, which is INFO and is not recorded. ``late_release`` ends a late
    result's line with the release it made, and is empty in time.
    """

    if is_working_set_absent_refusal(outcome):
        # The Worker holds no working dir for this id, so there is nothing this
        # dispatch could have captured and the ERROR would be a false alarm. The
        # Worker keeps no tombstone, so it cannot say WHICH of the benign causes
        # applies, and neither can this line. Any OTHER failure, including a
        # SERVER_NOT_FOUND without the pinned refusal message, takes the ERROR.
        _LOG.info(
            "final snapshot for server %s was refused by the Worker: it holds no "
            "working set for this id. Either the set was captured and its scratch "
            "GC'd already (a final snapshot whose result was lost in flight, or a "
            "periodic capture of the at-rest set, #2480), or the id was never "
            "hydrated on this Worker — all benign, so this is not reported as loss "
            "(#1713/#1790)%s",
            server_id.value,
            late_release,
        )
        return
    _LOG.error(
        "final snapshot FAILED for server %s: %s; publication of the final snapshot "
        "is unconfirmed, so a cross-worker re-placement may lose progression since "
        "the last periodic snapshot (#845/#847). Check authoritative Storage's "
        "current snapshot before recovery: this result carries no publication "
        "receipt and cannot distinguish a failed publish from a lost publish "
        "response (no retry exists for a stopped server)%s",
        server_id.value,
        outcome.message or outcome.status.value,
        late_release,
    )


@dataclass
class _Dispatch:
    """Mutable marker recording whether a start command was sent.

    Threaded into :meth:`StartServer._launch`, so its callers can read the
    dispatch boundary on both the normal-return and exception paths: once the
    start command MAY have reached the Worker, the assignment must stick.
    """

    attempted: bool = False
    # Whether the hydrate was sent: until then the Worker's working set is as it
    # was.
    hydrate_sent: bool = False


@dataclass(frozen=True)
class _FinalSnapshot:
    """What became of a stop's final snapshot, for the release that follows it.

    All of it unset is a snapshot that was not owed or found nothing to take (the
    ``awaiting_hydrate`` skip, working_set_absent): the release then leaves a
    recorded failure as it is, but for the record of the hold it ends.
    """

    # The dispatch TIMED OUT and the Worker may still be uploading, or it failed
    # while the data plane still commits its upload: the caller holds the
    # assignment.
    upload_may_be_live: bool = False
    # The instant the API read the answer, ``None`` with no answer.
    answered_at: dt.datetime | None = None
    # It published: the release clears a recorded failure.
    published: bool = False
    # It failed: the release records this.
    failure: FinalSnapshotFailure | None = None
    # The Worker refused it over a working set torn at rest, and recorded its
    # verdict: the release marks the row with that Worker.
    torn_worker_id: WorkerId | None = None


async def _record_final_snapshot(
    uow: UnitOfWork, server: Server, worker_id: WorkerId, snapshot: _FinalSnapshot
) -> None:
    """Write what became of ``worker_id``'s final snapshot, with its release.

    Called in the release's transaction once it landed, so a release that fails
    records nothing: the row stays held, and the reconciler takes the snapshot
    again. ``server`` is the row as read before the snapshot. A release that
    records nothing still clears a record of the hold it ends. A snapshot refused
    over a torn set marks the row. One that published clears the records of the
    player files that ``worker_id``'s working set holds (:class:`UnpublishedGroupFile`).
    """

    if snapshot.published:
        # The working set this snapshot published holds the files of the records
        # that name its Worker, as the last launch there wrote or kept them, at
        # rest under the stop: no launch can have written into it since. A record
        # that names no Worker stays: the last launch that carried its file may
        # have been refused before it wrote it, so no set is known to hold it.
        await uow.groups.clear_unpublished(
            server.id,
            [
                record
                for record in await uow.groups.list_unpublished(server.id)
                if record.worker_id == worker_id
            ],
        )
    if snapshot.failure is not None:
        await uow.servers.record_final_snapshot_failure(server.id, snapshot.failure)
    elif server.final_snapshot_failure is not None and (
        snapshot.published or _of_the_hold(server.final_snapshot_failure)
    ):
        await uow.servers.clear_final_snapshot_failure(
            server.id, server.final_snapshot_failure
        )
    if snapshot.torn_worker_id is not None and await uow.servers.mark_working_set_torn(
        server.id, snapshot.torn_worker_id
    ):
        _LOG.warning(
            "worker %s refused the final snapshot of server %s over a torn "
            "working set; the server is released, and no start of it is sent until "
            "a platform admin recovers the set and clears the mark (STORAGE.md "
            "Section 4.7, issue #3204)",
            snapshot.torn_worker_id.value,
            server.id.value,
        )


def _torn_by(worker_id: WorkerId, outcome: CommandOutcome) -> WorkerId | None:
    """The Worker that holds the set torn, if the final snapshot says so.

    The process is gone, so the set is at rest: a refusal over corrupt region
    files is the Worker's verdict that it is torn, recorded beside the set.
    """

    if outcome.transfer_failure_reason is TransferFailureReason.WORKING_SET_CORRUPT:
        return worker_id
    return None


def _of_the_hold(failure: FinalSnapshotFailure | None) -> bool:
    """Whether ``failure`` is the record of a held row, which its release ends."""

    return failure is not None and failure.reason == FINAL_SNAPSHOT_SESSION_ENDED


async def _mark_stopped(uow: UnitOfWork, server: Server, *, at: dt.datetime) -> bool:
    """Compare-and-set one server's desired state ``running -> stopped``.

    The single flip both stop paths share: :class:`StopServer` for one server,
    :class:`StopServersAssignedToWorker` for every server a drained Worker holds.
    Returns whether the compare-and-set applied; ``False`` means a concurrent
    transition already moved the row out of running, or off the Worker it was read
    on, which the two callers answer differently: a single stop raises a conflict,
    a drain skips that server. Either way the caller neither bumps nor decrements:
    the write that moved the row owns both.
    """

    server.desired_state = DesiredState.STOPPED
    server.updated_at = at
    return await uow.servers.update_lifecycle(
        server,
        expected_from=DesiredState.RUNNING,
        expected_assigned_worker_id=server.assigned_worker_id,
    )


def _reflect_release(server: Server, snapshot: _FinalSnapshot) -> None:
    """Reflect a release that landed onto the entity a stop returns.

    A release clears the hydrate mark and the recorded refusal with the
    assignment. It also shows what the release recorded of the final snapshot, or
    cleared of the hold, and the mark of a torn set, which the release writes only
    where none is set.
    """

    server.assigned_worker_id = None
    server.awaiting_hydrate = False
    server.final_snapshot_refusal = None
    if (
        snapshot.failure is not None
        or snapshot.published
        or _of_the_hold(server.final_snapshot_failure)
    ):
        server.final_snapshot_failure = snapshot.failure
    if server.working_set_torn_worker_id is None:
        server.working_set_torn_worker_id = snapshot.torn_worker_id


def _skips_hydrate(
    held: int | None,
    held_recorded: bool,
    store: StoreStamp,
    worker_id: WorkerId,
    server_id: ServerId,
) -> bool:
    """:func:`may_skip_hydrate`, logging a skip below the store's generation.

    That skip is the Worker's own publish whose answer it never got: the store's
    stamp names it as the publisher, from the generation it holds, which the API
    recorded in the Worker's current registration.
    """

    skip = may_skip_hydrate(held, store, worker_id, held_recorded=held_recorded)
    if skip and held is not None and held < store.generation:
        _LOG.info(
            "server %s: worker %s holds generation %s, behind the store's %s, which "
            "it published from base %s; the start keeps its working set instead of "
            "hydrating (issue #4005)",
            server_id.value,
            worker_id.value,
            held,
            store.generation,
            store.base,
        )
    return skip


def adoption_event(server: Server, actor_id: uuid.UUID | None) -> AuditEvent:
    """The audit row of a ``running`` write that adopts a live instance.

    The write clears the row's ``awaiting_hydrate``, set while its Worker is
    not known to hold the store's working set. From then on the instance's
    snapshots publish the working set it runs over the store, which may
    overwrite a restore or file edit made before the start. Both writers of
    ``running`` record it: ``StartServer._record_running`` and the state sink, for
    a Worker's report. ``_launch`` clears the mark before it sends a start, so a
    start's own instance records no row, except where a re-sent start that
    hydrates has marked the server again (CONTROL_PLANE.md Section 5).
    """

    return AuditEvent(
        operation=SERVER_ADOPT_INSTANCE,
        outcome=Outcome.SUCCESS,
        actor_id=actor_id,
        community_id=server.community_id.value,
        target_type=TARGET_SERVER,
        target_id=server.id.value,
    )


async def _hold_again(
    uow: UnitOfWork, server_id: ServerId, released: list[UnpublishedGroupFile]
) -> None:
    """Name again the holder and generation each record in ``released`` named.

    Token-guarded: a record made again since keeps what it names now.
    """

    async with uow:
        for record in released:
            if record.worker_id is not None:
                await uow.groups.hold_unpublished(
                    server_id, [record], record.worker_id, record.generation
                )
        await uow.commit()


async def _record_unanswered_launch(
    uow: UnitOfWork, server_id: ServerId, worker_id: WorkerId, owed: OwedGroupFiles
) -> None:
    """Name ``worker_id`` as where a launch that hydrated it carried the owed rows.

    Called when the launch's answer never came: it may be running there. A
    ``running`` report from ``worker_id`` then names that Worker as the holder of
    the files (:meth:`GroupRepository.resolve_unanswered_launch`). Only after a
    hydrate that landed: the Worker refuses a hydrate while it holds an instance of
    the server, and a start while it holds one without writing anything, so each
    instance it reports running since was launched by this launch or a later one,
    and a later one carries every row still owed. Token-guarded, so a row made
    again since stays as it is. A failed write is logged, and the rows stay owed.
    """

    if not owed.marks and not owed.unpublished:
        return
    try:
        async with uow:
            await uow.groups.record_unanswered_launch(
                server_id, owed.marks, owed.unpublished, worker_id
            )
            await uow.commit()
    except Exception:
        _LOG.warning(
            "could not record the unanswered launch of server %s on worker %s; the "
            "player files it carried stay owed",
            server_id.value,
            worker_id.value,
            exc_info=True,
        )


async def _generation_after_launch(
    store_generation: StoreGenerationReader,
    community_id: CommunityId,
    server_id: ServerId,
    worker_id: WorkerId,
) -> int | None:
    """The store's generation once a launch on ``worker_id`` succeeded.

    For the records the launch names, so that a publish from ``worker_id`` above it
    took a working set packed after that launch
    (:meth:`UnpublishedGroupFile.published_in`). The Worker runs a launch of a
    server only once a snapshot of it queued ahead has answered, and a snapshot body
    that outlives its answer, at its deadline or with its session, can no longer
    start an upload. A set packed before the launch can still publish after it only
    through an upload the API holds whole and goes on committing after the snapshot
    answered. That upload is in flight until it has published, so the generation is
    ``None`` while one of the server from ``worker_id`` is, and is read only once
    none is. ``None`` too when Storage could not be read. A start never drops a
    record with no generation from the stamp; only a snapshot whose answer is
    recorded clears it.
    """

    try:
        if not await store_generation.uploads_settled(
            community_id=community_id,
            server_id=server_id,
            worker_id=worker_id,
            timeout=0,
        ):
            return None
        stamp = await store_generation.current_stamp(
            community_id=community_id, server_id=server_id
        )
    except Exception:
        _LOG.warning(
            "could not read the store generation after a launch of server %s; the "
            "player files it wrote stay owed until a snapshot's answer is recorded",
            server_id.value,
            exc_info=True,
        )
        return None
    return stamp.generation


async def _clear_applied_group_files(
    uow: UnitOfWork,
    store_generation: StoreGenerationReader,
    community_id: CommunityId,
    server_id: ServerId,
    worker_id: WorkerId,
    owed: OwedGroupFiles,
) -> None:
    """Record what a start's launch on ``worker_id`` did with the files it owed.

    Called once the Worker has answered that the launch succeeded. The start made
    each marked file current in the store and carried it, so it is in the store
    and in the working set the server runs, and its mark clears. The working set
    holds each unpublished file the start read too, carried or kept, so its record
    names ``worker_id``, at the store's generation now
    (:func:`_generation_after_launch`). Both are token-guarded, so a change
    committed since they were read stays as it is.
    """

    if not owed.marks and not owed.unpublished:
        return
    generation = await _generation_after_launch(
        store_generation, community_id, server_id, worker_id
    )
    async with uow:
        await uow.groups.clear_sync_pending(server_id, owed.marks)
        await uow.groups.hold_unpublished(
            server_id, owed.unpublished, worker_id, generation
        )
        await uow.commit()


async def _record_written_on_worker(
    uow: UnitOfWork,
    store_generation: StoreGenerationReader,
    community_id: CommunityId,
    server_id: ServerId,
    worker_id: WorkerId,
    owed: OwedGroupFiles,
) -> None:
    """Record the player files a launch on ``worker_id``'s working set holds there.

    Called once the Worker has answered that a restart or a re-dispatch succeeded.
    Its working set holds each unpublished file the launch read, carried or kept,
    so the record names ``worker_id``, token-guarded. The marks clear, token-guarded,
    so a group change committed since they were read stays owed, and each marked
    file is recorded as unpublished, held by ``worker_id``, whatever the token: the
    Worker wrote it, and the store gets it only with that working set's next
    snapshot. Each record names the store's generation now
    (:func:`_generation_after_launch`).
    """

    if not owed.marks and not owed.unpublished:
        return
    generation = await _generation_after_launch(
        store_generation, community_id, server_id, worker_id
    )
    async with uow:
        await uow.groups.clear_sync_pending(server_id, owed.marks)
        await uow.groups.hold_unpublished(
            server_id, owed.unpublished, worker_id, generation
        )
        await uow.groups.mark_unpublished(
            server_id, [mark.kind for mark in owed.marks], worker_id, generation
        )
        await uow.commit()


def stopped_intent_action(server: Server, control_plane: ControlPlane) -> str | None:
    """The convergence a ``desired=stopped`` row is owed, or ``None`` for none.

    ``"redispatch_stop"`` or ``"clear_stale_assignment"``, the :class:`StopServer`
    method that converges the row. The one selection both callers share: the
    reconciler, which runs it once the row's grace has lapsed, and an operator
    stop of an already-stopped-intent row, which runs it now.
    """

    if server.assigned_worker_id is None:
        return None
    if server.observed_state in (ObservedState.STOPPED, ObservedState.CRASHED):
        # The process is gone either way, so the owed work is the RELEASE half
        # of the stop path, not another stop dispatch: re-drive the final
        # snapshot (if the Worker is connected) then clear the assignment. The
        # clear runs even when the Worker is gone. For observed=crashed the Worker
        # forgot the instance, so a stop would answer SERVER_NOT_FOUND and run
        # this same snapshot-then-release leg.
        return "clear_stale_assignment"
    if server.observed_state in (ObservedState.UNKNOWN, ObservedState.STOPPING):
        # unknown: an API restart or Worker disconnect interrupted a stop
        # mid-flight, or the Worker cannot tell how a failed stop ended. stopping:
        # the stop failed after the Worker emitted stopping, and the Worker, which
        # retries a stop it could not confirm, has not reported yet how it ended.
        # If the Worker is connected, redispatch the stop, which retries it for
        # real. If the Worker is gone there is nobody to command, so clear the
        # assignment (DB-only), which also converges stopping to unknown, so the
        # released row is at rest.
        if not control_plane.is_worker_connected(worker_id=server.assigned_worker_id):
            return "clear_stale_assignment"
        return "redispatch_stop"
    if not control_plane.is_worker_connected(worker_id=server.assigned_worker_id):
        return None
    return "redispatch_stop"


@dataclass(frozen=True)
class StartServer:
    """Place and start a server (server:start, FR-SRV-2).

    Ensure-on-start (FR-VER-3): before placement, the resolved server JAR is made
    present in the content-addressed pool and its content key recorded on the
    server. A download can take minutes, so the ensure runs under neither the
    lifecycle lock nor a transaction. The start therefore checks the server twice,
    each time under the lock: before the ensure, so that a start it must refuse
    downloads nothing, and after it, as the server may have changed meanwhile. A
    download/verify failure fails the start with no Worker placed and no
    desired-state flip. The working set keeps the EULA write made before it.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    clock: Clock
    jar_provisioner: JarProvisioner
    store_generation: StoreGenerationReader
    file_store: FileStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    bedrock_tunnel_sync: BedrockTunnelSync = NullBedrockTunnelSync()
    # The withdrawn-intent count a start reads before its intent exists and checks
    # right before it sends (``stop_intents.py``). Process-wide in production,
    # shared with every StopServer and the drain; the private default only serves
    # the call sites (unit tests) that never race a stop.
    stop_intents: StopIntentCounter = field(default_factory=StopIntentCounter)
    # Held across an intent's count read and commit, and across a revert's check
    # and write (``start_intent_lock.py``). Process-wide in production, shared by
    # every StartServer and the drain; the private default only serves the call
    # sites (unit tests) that never race a second start or a drain of one server.
    start_intent_lock: StartIntentLock = field(default_factory=StartIntentLock)
    # Which Worker holds nothing for each server (``nothing_held.py``): a start
    # forgets its server's mark as it is enqueued. Process-wide in production,
    # shared with the snapshot scheduler and every StopServer; the private default
    # only serves the call sites (unit tests) that read no mark.
    nothing_held: NothingHeld = field(default_factory=NothingHeld)
    # The RCON password of the server.properties seed each start carries
    # (``_launch``).
    token_generator: Callable[[], str] = field(default=new_rcon_password)
    # The ``server.public_base_url`` the seed's resource-pack URL is built on.
    public_base_url: str = ""
    # Where a start that adopts a live instance records it (``_record_running``).
    # Production wires the real recorder; the default only serves the call sites
    # (unit tests) that assert no audit row.
    audit: AuditRecorder = NullAuditRecorder()
    # The operator's ``memory_limit.max_mb``, which a server with no limit of its
    # own runs and is placed under, and which caps a stored limit above it.
    # ``None``: no ceiling, so a server with no limit runs with none.
    max_memory_limit_mb: int | None = None
    # Runs the steps an interrupted restore or plugin change left
    # (``RestoreBackup.finish``).
    # ``None`` only at the call sites (unit tests) with no restore: a marked server is
    # then refused.
    finish_restore: FinishOwedSteps | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        accept_eula: bool = False,
        actor_id: uuid.UUID | None = None,
    ) -> Server:
        # ``actor_id`` is the user whose start this is, for the audit row of an
        # adoption; ``None`` for a scheduled start.
        # A server of another community is not found before the lock: the lock's
        # 409 server_busy would say that it exists and that another operation
        # holds it.
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            owed = await unfinished(self.uow, server)
        if owed is Unfinished.STEPS:
            await finish_owed_steps(
                self.finish_restore, community_id=community_id, server_id=server_id
            )
        async with self.lifecycle_lock.hold(server_id) as lock, self.uow:
            server = await self._load_startable(community_id, server_id)
            # The server is stopped, and no other start can commit while the lock is
            # held: a stop counted from here on is one of a start made during the
            # ensure below.
            stops_before = self.stop_intents.current(server_id)
            # EULA gate: starting without acceptance would crash the Minecraft
            # process immediately ("You need to agree to the EULA").
            if accept_eula:
                await lock.ensure_held()
                # Drop the records of the published player files first, as below:
                # this write makes the API the store's publisher.
                await drop_published_group_files(
                    self.uow,
                    self.store_generation,
                    community_id=community_id,
                    server_id=server_id,
                )
                # eula.txt: a fixed root name the member-name rule admits, so this
                # write does not ask it.
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path="eula.txt",
                    content=b"eula=true\n",
                )
            else:
                await self._check_eula(community_id, server_id)
        # The ensure resolves the latest build from the catalog and downloads only
        # when the source fingerprint changed.
        provisioned = await self._ensure_jar(server)
        jar_for = (server.server_type, server.mc_version)

        # An at-rest-gated operation (restore, delete, file edit) holds the same lock
        # for its whole check-mutate-commit, so this start cannot flip
        # desired=running into the middle of a Storage mutation. The lock is held
        # only across the flip+commit: once the intent is durable the gated ops see
        # desired=running and 409, so the slow network launch needs no lock.
        async with self.lifecycle_lock.hold(server_id) as lock, self.uow:
            server = await self._load_startable(community_id, server_id)
            if (
                server.server_type,
                server.mc_version,
            ) != jar_for or self.stop_intents.current(server_id) != stops_before:
                # During the ensure, either an update gave the server another type or
                # version, so the JAR is not its own, or another start ran and was
                # stopped, and that stop is newer than this start.
                raise LifecycleTransitionConflictError(str(server_id.value))
            await self._check_eula(community_id, server_id)
            # The owed player-group files below are in-place working-set writes.
            await lock.ensure_held()
            # First drop the records of the files a snapshot of their holder
            # published, as the store's stamp shows: read before the write below,
            # which would make the API its publisher. The drop commits at once, so
            # a start that fails after that write, such as one no Worker can take,
            # keeps it.
            await drop_published_group_files(
                self.uow,
                self.store_generation,
                community_id=community_id,
                server_id=server_id,
            )
            # Make the player-group file changes this server is owed: an OP /
            # whitelist change made while it ran could not be written then, and a
            # hydrate only ships what the store holds. The lifecycle lock is held,
            # and the server was read unassigned above, so no final snapshot is in
            # flight that could publish over the write (a stop keeps the assignment
            # until its snapshot settles). It is also BEFORE the skip-hydrate
            # decision below: the write advances the store generation, so a Worker
            # still holding the previous run's scratch reads as stale and hydrates
            # instead of booting the pre-edit file. A file the store already holds
            # current is not written, so a Worker holding a working set at least as
            # new as the store's (a stop whose final snapshot failed left it) may
            # still hold the pre-edit file: the start carries the files for the
            # Worker to write. A file a launch wrote into a Worker's working set
            # only is carried and not written, as ``regenerate_pending_group_files``
            # says. A storage failure raises here, before the flip, so the server is
            # not started with a file known to be stale.
            owed_group_files = await regenerate_pending_group_files(
                self.uow,
                self.file_store,
                community_id=community_id,
                server_id=server_id,
            )
            # The JAR-change check below compares the resolved JAR with the one last
            # known to be on the Worker, not with the recorded key: a start records
            # that before its hydrate, which may fail or be skipped.
            delivered_key = server.config.get(JAR_DELIVERED_CONFIG_FIELD)
            worker_id = await self._place(
                server,
                preferred_worker_id=await self._failed_save_worker(
                    community_id, server
                ),
            )
            server.desired_state = DesiredState.RUNNING
            server.assigned_worker_id = worker_id
            config = {**server.config, JAR_KEY_CONFIG_FIELD: provisioned.key}
            if provisioned.source is not None:
                config[JAR_SOURCE_CONFIG_FIELD] = provisioned.source
            server.config = config
            server.updated_at = self.clock.now()
            # Any failure across the CAS+commit window, this task being cancelled at an
            # await included, must release the placement reservation (the slot
            # _place tentatively took), or it leaks permanently: a never-committed
            # server id never appears in the authoritative tally, so no reconnect
            # rebuild reclaims it. A client disconnect does not cancel this task: on
            # the shipped uvicorn (h11) and Starlette ``BaseHTTPMiddleware`` stack, a
            # disconnect reaches only a handler that reads the request body. Releasing
            # on an ambiguous commit failure is safe: if the commit actually landed,
            # the committed count undercounts by one until the reconnect rebuild.
            try:
                # The flip assumes the at-rest row this start read under the lock.
                await lock.ensure_held()
                # From the count read to the commit (``start_intent_lock.py``): a
                # failed start's revert holds the same lock from its check to its
                # write, so this intent cannot land in between, and the count read
                # here already holds the revert's bump.
                async with self.start_intent_lock.hold(server_id):
                    # Read before this start's intent exists: a stop can only
                    # withdraw the intent after the compare-and-set below lands, so
                    # its bump always comes after this read. Read after the commit, a
                    # stop and a newer start on the same Worker could both fit in
                    # before it.
                    stop_intent_count = self.stop_intents.current(server_id)
                    # The torn mark again, under the row's lock: a Worker's
                    # registration may have marked the server since the read above,
                    # and the compare-and-set below does not look at the mark.
                    # Nothing is placed or dispatched, but the EULA and the owed
                    # player-group files above may be written.
                    torn = await self.uow.servers.lock_working_set_torn(server_id)
                    if torn is not None:
                        raise WorkingSetTornError(str(server_id.value))
                    applied = await self.uow.servers.update_lifecycle(
                        server,
                        expected_from=DesiredState.STOPPED,
                        expected_assigned_worker_id=None,
                        write_config=True,
                    )
                    if not applied:
                        # A concurrent start won the compare-and-set. Abort before
                        # dispatch or any committed count change, so the lost race
                        # causes no double placement (FR-SRV-2).
                        raise LifecycleTransitionConflictError(str(server_id.value))
                    await self.uow.commit()
                    # Confirm the placement reservation as a committed assignment; a
                    # no-op if a reconnect rebuild already counted this row. Confirm
                    # HERE, with no await after the commit returns, not after the
                    # ``async with`` block: the UoW ``__aexit__`` awaits
                    # rollback()/close(), where a CancelledError (or a teardown error)
                    # would leave the committed reservation neither confirmed nor
                    # released, leaking it permanently.
                    self.control_plane.increment_assignment(
                        worker_id=worker_id, server_id=server_id
                    )
            except (Exception, asyncio.CancelledError):
                self.control_plane.release_reservation(
                    worker_id=worker_id, server_id=server_id
                )
                raise

        # Generation-gated skip-hydrate: the placed Worker may already hold a working
        # set at least as fresh as the store (such as the scratch a same-worker stop
        # left behind when its final snapshot failed or never arrived, or the one a
        # start hydrated before its launch failed; a final snapshot that publishes
        # removes the scratch), or the lineage of the store's generation when it
        # published that generation itself and lost the answer, in the registration
        # the API recorded its held generation in. Hydrating would unpack the snapshot
        # OVER the Worker's newer scratch, rolling back region data while playerdata
        # survives.
        # The store read waits for a publish already past its assignment fence. A
        # final snapshot that failed at the Worker's deadline released the hold, but
        # its upload can still be committing, and its fence passed while nobody was
        # assigned. Read before that publish, the generation would let this Worker
        # skip the hydrate and run on the world that publish replaces. The
        # assignment committed above, so the fence refuses any publish that reaches it
        # after this read.
        # A failure of these reads (a transient Storage error on ``current_stamp``)
        # is a PRE-dispatch failure, so the committed intent compensates back as a
        # failed hydrate does. Otherwise the caller would see "start failed" while
        # desired=running survives and the reconciler starts the server later.
        try:
            held_generation = self.control_plane.held_generation(
                worker_id=worker_id, server_id=server_id
            )
            held_recorded = self.control_plane.held_generation_recorded(
                worker_id=worker_id, server_id=server_id
            )
            store = await self.store_generation.current_stamp(
                community_id=community_id, server_id=server_id
            )
        except Exception as exc:
            await self._compensate(
                community_id,
                server_id,
                worker_id,
                stop_intent_count=stop_intent_count,
                original=exc,
            )
            raise
        jar_changed = provisioned.key != delivered_key and delivered_key is not None
        skip_hydrate = _skips_hydrate(
            held_generation, held_recorded, store, worker_id, server_id
        )
        if skip_hydrate and jar_changed:
            # The JAR updated but the Worker holds a fresh working set. World safety
            # wins: skipping the hydrate avoids rolling back region data. Only a
            # hydrate delivers the new key, so each start that skips the hydrate until
            # then warns again. One comes once the scratch is gone (a clean stop's
            # final snapshot removes it), on another Worker, or after a store write
            # moves the store past the held set before a start. A publish from the
            # running set does not do it: the Worker declares the generation it
            # published, so held still equals store, and one whose answer was lost
            # leaves the store's stamp naming the Worker's own publish from what it
            # holds.
            _LOG.warning(
                "server %s JAR updated (%s -> %s) but skip-hydrate is active "
                "(held generation %s, store %s published by %s from base %s); the "
                "new JAR will not be delivered until the next full hydrate",
                server_id.value,
                delivered_key,
                provisioned.key,
                held_generation,
                store.generation,
                store.publisher,
                store.base,
            )

        dispatch = _Dispatch()
        try:
            outcome = await self._launch(
                server,
                community_id,
                server_id,
                worker_id,
                dispatch,
                skip_hydrate=skip_hydrate,
                stop_intent_count=stop_intent_count,
                # Skipped, the launch runs the working set the Worker holds, which
                # may still hold the marked files from before the change (see the
                # regeneration above). A hydrate delivers the store's, which hold
                # the marked files but not the ones only a Worker's working set
                # holds. ``_launch`` picks which ride the start.
                owed=owed_group_files,
            )
        except LifecycleTransitionConflictError:
            # The intent is no longer this start's (see ``_launch``): the write that
            # moved it owns the row and its load, so there is nothing to revert.
            raise
        except SnapshotUploadInFlightError:
            # The wait for this Worker's upload ran out before the hydrate was sent.
            # Keep the Worker, as for a hydrate refused BUSY below, so the reconciler
            # retries the start on it. On ``_launch``'s replay with a hydrate the
            # start was sent already, which keeps the Worker as it is.
            if not dispatch.attempted:
                await self._record_unknown(
                    server, worker_id, owe_again=owed_group_files.marks
                )
            raise
        except Exception as exc:
            # A timeout/lost-response AFTER the start was sent MAY have been applied by
            # the Worker: keep desired=running and the assignment, so the reconciler
            # redispatches to the SAME Worker, where an INVALID_STATE resolves it as
            # already-running. Only a PRE-dispatch failure never reached the Worker,
            # so the committed intent is safe to compensate: a hydrate the Worker was
            # not connected for, or the re-read before the send raising (a database
            # error). A hydrate that reached the Worker and got no answer keeps the
            # Worker instead, as one refused BUSY does below: the lost answer may have
            # said an instance runs there.
            if not dispatch.attempted and _unanswered_hydrate(exc):
                await self._record_unknown(
                    server, worker_id, owe_again=owed_group_files.marks
                )
            elif not dispatch.attempted:
                await self._compensate(
                    community_id,
                    server_id,
                    worker_id,
                    stop_intent_count=stop_intent_count,
                    original=exc,
                )
            raise
        if outcome.success:
            # The files regenerated above are in the working set the server now
            # runs, so their marks clear only here. A start that ends any other way,
            # cancelled or interrupted included, leaves them owed. A file only a
            # Worker's working set held stays owed until a snapshot publishes it.
            await _clear_applied_group_files(
                self.uow,
                self.store_generation,
                community_id,
                server_id,
                worker_id,
                owed_group_files,
            )
            return server
        if outcome.status is CommandStatus.INVALID_STATE:
            # The Worker refused the START, or its HYDRATE, because an instance of this
            # server is ALREADY live on the assigned Worker: the code's only meaning
            # there (see the module docstring). Compensating (desired=stopped +
            # unassign) would orphan that live instance: its StatusChange(running) is
            # dropped at the ownership guard once unassigned, and a later start would
            # place a SECOND instance on a different Worker. So converge as
            # redispatch_start does: record observed=running and KEEP desired=running
            # + the assignment.
            if dispatch.attempted:
                # The user's start IS satisfied.
                await self._record_running(
                    server,
                    worker_id,
                    answered_at=outcome.answered_at,
                    actor_id=actor_id,
                )
                return server
            # A refused hydrate means this start launched nothing: the instance was
            # there before it, on whatever working set it had, which may be older
            # than the store's. So the player files are owed again (see
            # ``_record_running``), the start did not happen as asked, and the user
            # gets the start verb's "already running" conflict instead of a success.
            await self._record_running(
                server,
                worker_id,
                answered_at=outcome.answered_at,
                actor_id=actor_id,
                owe_again=owed_group_files.marks,
            )
            _LOG.warning(
                "worker %s refused the hydrate for server %s because it already "
                "runs an instance of it; this start does not give that Worker back",
                worker_id.value,
                server_id.value,
            )
            raise InvalidLifecycleTransitionError(str(server_id.value))
        failure = _dispatch_failure(
            server_id=server_id, kind="StartServer", outcome=outcome
        )
        if dispatch.attempted and outcome.status in (
            CommandStatus.BUSY,
            CommandStatus.UNAVAILABLE,
            CommandStatus.EXPIRED,
        ):
            # The Worker refused the START with BUSY: another mutating lifecycle
            # command for this id is in flight, or the Worker holds a failed-stop
            # orphan its converger is still resolving. The outcome is UNKNOWN and this
            # exact start will be accepted later. Unlike INVALID_STATE, we MUST NOT
            # converge observed=running here: the raced original may still FAIL, and
            # the orphan may be a process that is already dead. So neither
            # record-running nor compensate: KEEP desired=running + the assignment, and
            # raise so the caller sees a retryable conflict. A later reconcile tick
            # takes the redispatch_start path to the SAME Worker. A PRE-dispatch BUSY,
            # a hydrate refused for either reason, keeps the Worker too, in the arm
            # below.
            #
            # UNAVAILABLE and EXPIRED keep it the same way, as ``place_and_start``
            # does: an UNAVAILABLE start may have left a container the driver could
            # not end, and an EXPIRED one may have waited behind a restart of the
            # server. The hydrate of ``_launch``'s replay, sent after the start, is
            # kept on these answers too.
            raise failure
        if (
            not dispatch.attempted
            and outcome.status in _HYDRATE_REFUSALS_KEEPING_THE_WORKER
        ):
            # The Worker refused the HYDRATE with an answer that leaves an instance
            # of this server there possible. Compensating would let a later start
            # place it on another Worker while that instance runs. So keep
            # desired=running and the assignment for the reconciler's
            # redispatch_start to this Worker, and record what is known.
            await self._record_unknown(
                server, worker_id, owe_again=owed_group_files.marks
            )
            raise failure
        # A failed transfer's ``swap_began`` is not read here, unlike in
        # ``redispatch_start``. The row's mark is this placement's own, and the
        # release below clears it. A row the release skips, because a stop or drain
        # withdrew the intent, keeps that mark: this Worker never hydrated under the
        # placement, and clearing it would let the final snapshot publish a stale or
        # absent scratch over the store.
        await self._compensate(
            community_id,
            server_id,
            worker_id,
            stop_intent_count=stop_intent_count,
            original=failure,
        )
        raise failure

    async def place_and_start(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        """Place a desired-running, unassigned server and dispatch its start.

        The reconciler's compensation-failure orphan path: the start intent already
        committed (``desired_state=running``) but the server has no assigned Worker,
        so the normal placement+dispatch never completed. Unlike :meth:`__call__`,
        the failure handling does NOT revert the desired state: the running intent
        is authoritative and was not created here. Raises the same typed errors as a
        normal start.

        By the assignment stickiness of the module docstring, the failure handling
        keys on WHERE the launch failed:

        - During placement or jar provisioning -> nothing was assigned yet, and a later
          tick tries again.
        - After the assignment committed, before the start command was dispatched (a
          failed hydrate) -> safe: ``_unassign`` so a later tick re-places. No start
          ever reached a Worker, so re-placing elsewhere cannot double-start. These
          exceptions keep the assignment:

          - the re-read just before the send raising (a database error): the
            hydrate succeeded, so the start is re-sent to the same Worker (see
            ``_launch``);
          - a hydrate refused ``INVALID_STATE``: the Worker already runs an
            instance of the server, so this records observed=running, as
            ``redispatch_start`` does, and returns;
          - a hydrate refused ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED``, or one that
            got no answer: the Worker may run an instance, so this records
            observed=unknown and raises, and the next tick retries this Worker;
          - a wait for the Worker's uploads that used the hydrate budget: no
            hydrate was sent, and the server stays on this Worker so that the
            retry's hydrate serves what the upload publishes. This too records
            observed=unknown and raises.
        - After the start was dispatched (a failed outcome, or a timeout/lost-response
          ``WorkerUnavailableError``, where the command MAY have been applied) -> KEEP
          the assignment. Subsequent ticks then take the ``redispatch_start`` path to
          the SAME Worker.
        """

        # The JAR first, under neither the lifecycle lock nor a transaction, with the
        # row checked before and after, as in ``__call__``.
        async with self.uow:
            server = await self._load_orphan(community_id, server_id)
        provisioned = await self._ensure_jar(server)
        jar_for = (server.server_type, server.mc_version)

        async with self.lifecycle_lock.hold(server_id) as lock, self.uow:
            server = await self._load_orphan(community_id, server_id)
            if (server.server_type, server.mc_version) != jar_for:
                # Stopped, updated and started again meanwhile: a later tick ensures
                # the JAR it now needs.
                raise LifecycleTransitionConflictError(str(server_id.value))
            # Make the owed player-group file changes first, as ``__call__`` does: this
            # path always hydrates, so the store is what gets launched, with the
            # files it carries written over it. No Worker
            # holds an unassigned server, so no snapshot can publish over the write.
            # Nor can the Worker placed below before its hydrate lands, even when a
            # refused hydrate keeps it: the placement marks the row
            # ``awaiting_hydrate``. The lifecycle lock keeps a second placement of the
            # same orphan from interleaving. A storage failure raises before a Worker
            # is placed.
            # The owed files are in-place working-set writes.
            await lock.ensure_held()
            # As in ``__call__``.
            await drop_published_group_files(
                self.uow,
                self.store_generation,
                community_id=community_id,
                server_id=server_id,
            )
            owed_group_files = await regenerate_pending_group_files(
                self.uow,
                self.file_store,
                community_id=community_id,
                server_id=server_id,
            )
            # Unlike ``__call__``, no preference for the Worker a failed final
            # snapshot names: this path always hydrates, so on that Worker it would
            # hydrate over the newer working set.
            worker_id = await self._place(server)
            server.assigned_worker_id = worker_id
            config = {**server.config, JAR_KEY_CONFIG_FIELD: provisioned.key}
            if provisioned.source is not None:
                config[JAR_SOURCE_CONFIG_FIELD] = provisioned.source
            server.config = config
            server.updated_at = self.clock.now()
            # Release the placement reservation on any failure across the CAS+commit
            # window, as ``__call__`` does.
            try:
                # As in ``__call__``.
                await lock.ensure_held()
                # From the count read to the commit, as in ``__call__``.
                async with self.start_intent_lock.hold(server_id):
                    # Read before this placement's intent exists, as ``__call__``
                    # does.
                    stop_intent_count = self.stop_intents.current(server_id)
                    # The torn mark again, as in ``__call__``.
                    torn = await self.uow.servers.lock_working_set_torn(server_id)
                    if torn is not None:
                        raise WorkingSetTornError(str(server_id.value))
                    applied = await self.uow.servers.update_lifecycle(
                        server,
                        expected_from=DesiredState.RUNNING,
                        expected_assigned_worker_id=None,
                        write_config=True,
                    )
                    if not applied:
                        # A concurrent assignment (a real start or another reconcile
                        # tick) won the compare-and-set; abort before dispatch or any
                        # committed count change.
                        raise LifecycleTransitionConflictError(str(server_id.value))
                    await self.uow.commit()
                    # Confirm the placement reservation HERE, with no await after the
                    # commit returns, as ``__call__`` does.
                    self.control_plane.increment_assignment(
                        worker_id=worker_id, server_id=server_id
                    )
            except (Exception, asyncio.CancelledError):
                self.control_plane.release_reservation(
                    worker_id=worker_id, server_id=server_id
                )
                raise

        dispatch = _Dispatch()
        try:
            outcome = await self._launch(
                server,
                community_id,
                server_id,
                worker_id,
                dispatch,
                stop_intent_count=stop_intent_count,
                # The hydrate delivers the store's files, which hold the marked
                # ones but not the ones only a Worker's working set holds.
                owed=owed_group_files,
            )
        except WorkerUnavailableError as exc:
            # A timeout/lost-response AFTER the start was sent MAY have been applied by
            # the Worker: keep the assignment so the next tick redispatches to the
            # SAME Worker. Only a pre-dispatch unavailable is safe to unassign, and not
            # a hydrate that got no answer: it is kept as in ``__call__``.
            if not dispatch.attempted and _unanswered_hydrate(exc):
                await self._record_unknown(
                    server, worker_id, owe_again=owed_group_files.marks
                )
            elif not dispatch.attempted:
                await self._unassign(
                    community_id,
                    server_id,
                    worker_id,
                    stop_intent_count=stop_intent_count,
                    original=exc,
                )
            raise
        except SnapshotUploadInFlightError:
            # Kept on this Worker for the next tick, as ``__call__`` keeps it. This
            # path always hydrates, so nothing was sent yet.
            await self._record_unknown(
                server, worker_id, owe_again=owed_group_files.marks
            )
            raise
        if not outcome.success:
            if not dispatch.attempted and outcome.status is CommandStatus.INVALID_STATE:
                # The placed Worker refused the HYDRATE because it already runs an
                # instance of this server. Unassigning would let a later tick place
                # the server on another Worker while this instance runs. Keep this
                # Worker and converge as redispatch_start does, owing again the player
                # files this placement regenerated for a launch that did not happen.
                # Nothing failed, so this returns, and the reconciler counts no
                # failure.
                await self._record_running(
                    server,
                    worker_id,
                    answered_at=outcome.answered_at,
                    # No user is behind the reconciler's placement.
                    actor_id=None,
                    owe_again=owed_group_files.marks,
                )
                _LOG.warning(
                    "worker %s refused the hydrate for server %s because it "
                    "already runs an instance of it; this placement does not give "
                    "that Worker back",
                    worker_id.value,
                    server_id.value,
                )
                return server
            failure = _dispatch_failure(
                server_id=server_id, kind="StartServer", outcome=outcome
            )
            # A failed START outcome may reflect a command the Worker partially
            # applied; keep the assignment for a same-Worker redispatch. A failed
            # HYDRATE outcome (not dispatched) never reached the start, so unassign,
            # unless its answer leaves an instance of this server on the Worker
            # possible: then keep the Worker, as ``__call__`` does. As there, a failed
            # transfer's ``swap_began`` is not read.
            if not dispatch.attempted:
                if outcome.status in _HYDRATE_REFUSALS_KEEPING_THE_WORKER:
                    await self._record_unknown(
                        server, worker_id, owe_again=owed_group_files.marks
                    )
                else:
                    await self._unassign(
                        community_id,
                        server_id,
                        worker_id,
                        stop_intent_count=stop_intent_count,
                        original=failure,
                    )
            raise failure
        # As in ``__call__``.
        await _clear_applied_group_files(
            self.uow,
            self.store_generation,
            community_id,
            server_id,
            worker_id,
            owed_group_files,
        )
        return server

    async def redispatch_start(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        store: StoreStamp | None = None,
    ) -> Server:
        """Re-send the start to an assigned, desired-running server.

        The reconciler's stale-intent path: the start intent committed and a Worker
        is assigned, but the launch was never sent (crash between commit and
        dispatch) or the Worker is not actually running it. The intent and
        assignment stand; only the dispatch is replayed. A failure reverts neither: a
        later reconcile tick retries under backoff. The placement load was already
        counted on the original assignment, so it is not incremented again.

        The row's ``awaiting_hydrate`` mark is set before a hydrate, as a placement
        sets it. It is put back as it was when that hydrate cannot have replaced the
        Worker's working set, or cleared by ``_launch`` once it lands. ``_launch``
        also records the delivered JAR, and marks the server when the Worker refuses
        over a torn working set.

        It starts on the Worker's EXISTING working set when that is at least as
        fresh as the store: a hydrate would clobber the newer scratch and roll the
        world back to the last snapshot.

        An ``INVALID_STATE`` outcome means the Worker is already running the server
        (the hydrate/start guards reject a live instance): the divergence is in fact
        resolved, so we treat it as success rather than flipping the authoritative
        running intent to stopped. Any other failure raises for the next tick.

        The player-group files the server is owed ride the start: the Worker writes
        them into the working set it launches, the one it holds or the one the
        hydrate just gave it, and writes nothing while an instance runs. Nothing is
        written to the store. Only when the start succeeds do their marks clear and
        the files become unpublished, owed until a snapshot of that working set
        publishes; on any other answer they stay owed as they were, and the next
        launch writes the same files again.

        On the ``INVALID_STATE`` convergence we MUST record observed=running: the
        Worker performed no transition, so it will never emit a StatusChange to
        repair the cached observed state. Without this write the row stays diverged
        (e.g. observed=unknown after an API restart) and the reconciler re-selects
        and redispatches it every tick forever. We do not unassign: the instance is
        live and keeps its Worker. A write that clears the row's
        ``awaiting_hydrate`` records the adoption, with no actor
        (:meth:`_record_running`). This arm is deliberately NOT gated on whether the
        start was reached, so it also converges a refused HYDRATE: "already running"
        is the code's only meaning on either leg.
        """

        # Read before the load that finds the intent. Another start committed it, so
        # a stop of it may already be under way. A stop bumps only once its commit
        # has returned, so a bump made before this read belongs to a commit the load
        # below sees.
        stop_intent_count = self.stop_intents.current(server_id)
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            if (
                server.desired_state is not DesiredState.RUNNING
                or server.assigned_worker_id is None
            ):
                raise InvalidLifecycleTransitionError(str(server_id.value))
            if server.working_set_torn_worker_id is not None:
                # Held until a platform admin clears it, as in ``place_and_start``.
                raise WorkingSetTornError(str(server_id.value))
            worker_id = server.assigned_worker_id
            # As in ``__call__``.
            await drop_published_group_files(
                self.uow,
                self.store_generation,
                community_id=community_id,
                server_id=server_id,
            )
            owed = await render_pending_group_files(self.uow, server_id)

        # Generation-gated skip-hydrate: a same-worker restart must NOT
        # hydrate-clobber a live, newer working set, but MUST hydrate a stale one. Skip
        # the destructive hydrate only when the Worker holds a generation at least as
        # fresh as the store (its scratch is at least as new as the last snapshot), or
        # the one the store's stamp names as the base of the Worker's own publish of
        # the store's generation, whose answer it lost, when the API recorded it in
        # the Worker's current registration. Hydrate when the Worker reports NOTHING
        # held (None: a fresh/wiped/GC'd scratch, or a Worker too old to report) OR
        # holds a STALE generation (e.g. a leftover scratch another Worker has since
        # advanced past).
        #
        # The threshold is read straight from Storage. The generation advances
        # atomically with the working set it names, so there is no lag window in which
        # a Worker holding the prior generation could satisfy held >= store and
        # WRONGLY skip a hydrate it needs, a world rollback.
        #
        # ``store`` may be supplied by the reconciler, which already read it to pick
        # this redispatch's grace. Reusing that exact stamp keeps a store bump between
        # two reads from hydrating under the short held-start grace granted for a
        # command-only start.
        held_generation = self.control_plane.held_generation(
            worker_id=worker_id, server_id=server_id
        )
        held_recorded = self.control_plane.held_generation_recorded(
            worker_id=worker_id, server_id=server_id
        )
        if store is None:
            store = await self.store_generation.current_stamp(
                community_id=community_id, server_id=server_id
            )
        skip_hydrate = _skips_hydrate(
            held_generation, held_recorded, store, worker_id, server_id
        )
        # The row as this start read it when its own mark changed it, so that a
        # hydrate that leaves the Worker's tree as it was can put the mark back.
        marked: Server | None = None
        if not skip_hydrate:
            # The Worker does not hold the store's working set, so it owes the
            # hydrate, as after a placement: mark the row before the wait for its
            # uploads in ``_launch``, so that one arriving after the wait is refused
            # rather than committed over the hydrated set. Only while the intent is
            # still this one's, as the clear in ``_launch`` checks: a stop and a
            # newer start may have hydrated and cleared the mark on this Worker
            # since the load above.
            async with self.uow:
                current = await self.uow.servers.get_by_id(server_id)
                if current is None or not self._still_owns(
                    current, worker_id, stop_intent_count
                ):
                    raise LifecycleTransitionConflictError(str(server_id.value))
                if await self.uow.servers.mark_awaiting_hydrate(server_id, worker_id):
                    marked = current
                await self.uow.commit()
        dispatch = _Dispatch()
        try:
            outcome = await self._launch(
                server,
                community_id,
                server_id,
                worker_id,
                dispatch,
                skip_hydrate=skip_hydrate,
                stop_intent_count=stop_intent_count,
                owed=owed,
            )
        except (LifecycleTransitionConflictError, SnapshotUploadInFlightError):
            # The wait ran out, or the intent was withdrawn, before the hydrate
            # was sent: the Worker's tree is as it was.
            if marked is not None and not dispatch.hydrate_sent:
                await self._unmark(marked, worker_id, stop_intent_count)
            raise
        except WorkerUnavailableError as exc:
            # A hydrate the Worker never received leaves its tree as it was: it
            # had no session when the hydrate was dispatched, or this API lacks
            # the data-plane URL or credential to send one. One that timed out,
            # or whose session ended while it awaited its answer, may have
            # swapped the tree in, and the mark stays.
            if (
                marked is not None
                and not dispatch.attempted
                and not exc.upload_may_be_live
                and not exc.session_ended_in_flight
            ):
                await self._unmark(marked, worker_id, stop_intent_count)
            raise
        if outcome.success:
            await _record_written_on_worker(
                self.uow,
                self.store_generation,
                community_id,
                server_id,
                worker_id,
                owed,
            )
            return server
        if (
            marked is not None
            and not dispatch.attempted
            and (
                outcome.status in _HYDRATE_REFUSALS_BEFORE_THE_SWAP
                or outcome.swap_began is False
            )
        ):
            # The Worker refused the hydrate before it replaced anything, or its
            # transfer failed before the swap, as the Worker said. One that did not
            # say, an older Worker's, may have swapped.
            await self._unmark(marked, worker_id, stop_intent_count)
        if outcome.status is CommandStatus.INVALID_STATE:
            # No user is behind the reconciler's re-sent start.
            await self._record_running(
                server, worker_id, answered_at=outcome.answered_at, actor_id=None
            )
            return server
        if outcome.status is CommandStatus.BUSY:
            # A BUSY start (or hydrate) means the Worker is UNSETTLED (another mutating
            # lifecycle command for this id, or a failed-stop orphan), NOT "already
            # running". So we must NOT record observed=running: if the raced original
            # later FAILS, or the orphan turns out to be a process that already died,
            # the server is down and a speculative observed=running would stick (the
            # reconciler never re-selects it). Raise instead, recording no state; the
            # assignment and running intent stand, so a later reconcile tick retries
            # the redispatch once the Worker settles.
            raise _dispatch_failure(
                server_id=server_id, kind="StartServer", outcome=outcome
            )
        raise _dispatch_failure(
            server_id=server_id, kind="StartServer", outcome=outcome
        )

    async def _launch(
        self,
        server: Server,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        dispatch: _Dispatch | None = None,
        *,
        skip_hydrate: bool = False,
        stop_intent_count: int,
        owed: OwedGroupFiles,
    ) -> CommandOutcome:
        """Hydrate the working set then dispatch the launch; return the outcome.

        ``dispatch`` is an optional marker the caller passes to learn whether the
        start command was actually *sent* to the Worker, the dispatch boundary the
        orphan-placement path keys its failure handling on. It is flipped to
        ``attempted`` immediately before ``control_plane.start`` is called, so the
        caller can read it in BOTH the normal-return path and the ``except
        WorkerUnavailableError`` path: a timeout/lost-response on the start call
        means the command MAY have reached the Worker.

        Hydrate the working set BEFORE the launch (FR-DATA-4). A server with no
        published working set and no resolved JAR in the pool is a 204 (the Worker
        unpacks nothing, leaves the rest of its working dir as it is and records
        generation 0), so this is not an error. The failing step's outcome is
        returned (a failed hydrate short-circuits the launch); a
        :class:`WorkerUnavailableError` propagates. Compensation/cleanup policy is
        the caller's: this helper writes no DB row but the ``awaiting_hydrate`` mark,
        the delivered JAR a hydrate that lands records, and the torn mark.

        Just before the start is sent, the server row is re-read in its own unit of
        work, and ``stop_intent_count`` is compared with the server's count now
        (``stop_intents.py``). The caller read that count before the intent this
        launch serves existed. If a stop intent committed meanwhile, the row now names
        another Worker, or the count moved, this raises
        :class:`LifecycleTransitionConflictError` without sending the start. Every
        caller lets it propagate as is: the write that withdrew the intent owns the
        decrement and the release, so nothing is compensated. The same re-read runs
        after the wait for the Worker's uploads, before the hydrate.

        ``skip_hydrate`` SKIPS the hydrate and goes straight to start. Both
        ``__call__`` and ``redispatch_start`` decide it by a generation-gated check
        (:func:`_skips_hydrate`), since hydrating would unpack the last authoritative
        snapshot over the Worker's newer scratch and roll the world back.
        ``place_and_start`` (orphan re-placement) always hydrates.

        A skipped hydrate the Worker then REFUSES the start over, because the working
        set it was told to reuse is not on its disk, is replayed here with the full
        hydrate.

        A hydrate that SUCCEEDS refreshes the held-working-set inventory, so the
        generation-gated check, and the reconciler's short held-start grace, see what
        the Worker holds now rather than only what it advertised at registration (see
        ``record_held_generation``).

        The player files ``owed`` ride the start, as
        :meth:`OwedGroupFiles.carried` picks them for a launch that hydrates or
        skips: a replay with the hydrate carries every owed file.
        """

        if not skip_hydrate:
            # Wait first for this Worker's snapshot uploads of the server that are
            # still in flight. The Worker's command can end at its deadline, or the
            # Worker restart, while the API holds the whole body and goes on
            # committing it. Hydrated before that commit, the Worker would run on the
            # older generation, and the commit would then publish a world that run
            # does not contain; after it, the hydrate serves it. Only this Worker's
            # uploads: the commit-time fence refuses another Worker's while this one
            # is assigned. Every caller runs this outside the lifecycle lock and its
            # unit of work, and the wait holds nothing an upload needs. A skipped
            # hydrate does not wait: the Worker runs on the tree such an upload
            # packed, or a newer one, unless its host lost power since the pack. The
            # Worker makes the packed tree durable only once the upload's answer
            # reaches it, so the working set can then be older. An upload that
            # registers only after the wait is refused by the ``awaiting_hydrate``
            # mark, which every caller has set before it: the placement's commit,
            # ``redispatch_start`` and the replay below.
            #
            # The wait and the hydrate share one deadline, the hydrate budget from
            # the moment the wait begins, measured on the monotonic clock. A wait that
            # leaves no more than the command expiry margin raises before anything is
            # sent, since a command handed that little is dropped unsent, and the
            # Worker is not hydrated over the upload: ``__call__`` and
            # ``place_and_start`` keep the server on this Worker, as for a hydrate
            # refused BUSY, and ``redispatch_start`` changes nothing, so the
            # reconciler retries the start here without placing it again.
            budget = self.control_plane.hydrate_timeout_seconds()
            began = self.clock.monotonic()
            settled = await self.store_generation.uploads_settled(
                community_id=community_id,
                server_id=server_id,
                worker_id=worker_id,
                timeout=budget,
            )
            # Re-read the intent after the wait, whether it ended or ran out. The
            # wait can last the whole budget, and a start that hangs is what an
            # operator stops: a stop that committed meanwhile, or a row moved to
            # another Worker, means this start is no longer anybody's. Answer the
            # conflict and send nothing, as the re-read before the start does below.
            # Neither takes the lifecycle lock: a stop takes none, so the lock would
            # order nothing against the write that withdraws the intent.
            async with self.uow:
                current = await self.uow.servers.get_by_id(server_id)
            if current is None or not self._still_owns(
                current, worker_id, stop_intent_count
            ):
                raise LifecycleTransitionConflictError(str(server_id.value))
            # Read the authoritative generation BEFORE the transfer: the data plane
            # serves the store's generation at PULL time, and the counter is monotonic,
            # so this read is at or below what the Worker ends up holding. Recording it
            # therefore never overstates the held set, which would be unsafe: a later
            # start would then skip a hydrate it needs. A failed read costs only the
            # refresh, so it must not fail the launch.
            hydrated_generation: int | None = None
            if settled:
                hydrated_generation = await self._generation_before_hydrate(
                    community_id, server_id
                )
            remaining = budget - (self.clock.monotonic() - began)
            if (
                not settled
                or remaining <= self.control_plane.command_expiry_margin_seconds()
            ):
                _LOG.warning(
                    "start of server %s did not hydrate worker %s: waiting for the "
                    "worker's snapshot uploads of the server left too little of the "
                    "%ss hydrate budget to send the hydrate; the server stays on "
                    "that worker, and the start is retried there",
                    server_id.value,
                    worker_id.value,
                    budget,
                )
                raise SnapshotUploadInFlightError(str(server_id.value))
            # The hydrate replaces the Worker's working set with the store's, which
            # holds an older copy of each unpublished player file: until a launch
            # carrying them succeeds, no Worker's set is known to hold them. Named
            # before the hydrate is sent, so one whose answer is lost still counts.
            # Only a launch's success records one, and no other launch of the server
            # runs meanwhile, so a launch that read none has none to name.
            if owed.unpublished:
                async with self.uow:
                    await self.uow.groups.release_unpublished(server_id)
                    await self.uow.commit()
            if dispatch is not None:
                dispatch.hydrate_sent = True
            hydrate = await self.control_plane.hydrate(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                timeout_seconds=remaining,
            )
            if not hydrate.success:
                await _hold_torn_working_set(self.uow, server_id, worker_id, hydrate)
                if owed.unpublished and (
                    hydrate.status in _HYDRATE_REFUSALS_BEFORE_THE_SWAP
                    or hydrate.swap_began is False
                ):
                    # The Worker's working set is as it was, so each record names
                    # again the Worker it named before the release above.
                    await _hold_again(self.uow, server_id, owed.unpublished)
                return hydrate
            # The unpack succeeded, so the Worker's scratch IS the store's working set
            # at (at least) that generation. Record it ONLY now.
            #
            # Prefer the generation the Worker DECLARED it served over the pre-dispatch
            # read above: the declaration is the Worker's own marker write, taken at
            # hydrate completion, so it cannot understate the way the pre-read can, when
            # a publish lands in between. The pre-read stays as a floor for an older
            # Worker that declares nothing.
            recorded_generation = (
                hydrate.held_generation
                if hydrate.held_generation is not None
                else hydrated_generation
            )
            if recorded_generation is not None:
                self.control_plane.record_held_generation(
                    worker_id=worker_id,
                    server_id=server_id,
                    generation=recorded_generation,
                )
        # Re-read the intent right before the start goes out. A stop takes no exclusion
        # against a launch, so one can commit while this launch hydrates (which can
        # take minutes) or reads the store generation. The Worker answers that stop
        # SERVER_NOT_FOUND, because nothing runs yet, and the stop releases the row; a
        # start sent after it would launch an instance under a stopped, unassigned row
        # that nothing reconciles. The stop intent wins: answer the conflict and send
        # nothing. Nothing is compensated or unassigned here, because the stop owns the
        # placement decrement and the release. A row re-placed on another Worker
        # meanwhile is refused the same way.
        #
        # The re-read cannot see two things: a stop that commits after it, and a stop
        # followed by a newer start on this same Worker, which leaves the row looking
        # exactly as this start left it. The stop-intent count covers both
        # (``stop_intents.py``). The compare runs after the re-read's unit of work has
        # closed, and nothing from it to the enqueue in ``control_plane.start`` awaits,
        # so a stop that has not bumped by then is enqueued after this start, and the
        # Worker's per-server lane runs it as a real stop.
        #
        # The same unit of work clears the row's ``awaiting_hydrate``: the Worker now
        # holds the store's working set, because the hydrate above landed, or its held
        # generation is at least the store's or the base of its own publish of the
        # store's, so its snapshots may publish again. That is true of this start's
        # placement only. A stop may have released the row meanwhile and a newer start
        # placed it on this same Worker, whose hydrate has not landed. So the clear runs
        # only once the re-read passes the compare, and its write also asserts the
        # row's ``updated_at`` as that read saw it. A settings edit or a restart moves
        # that stamp too, and one committed between the read and the write would make
        # the clear miss, so that the start's own instance is later recorded as an
        # adoption. So the re-read takes the row's lock first and holds it to the
        # commit. The compare runs again after the unit of work closes, for the enqueue
        # (above).
        #
        # A hydrate that landed also records the JAR it delivered: the data plane
        # injected the key the row records, so the Worker now holds that
        # ``server.jar``. It is the key the JAR-change check in ``__call__`` compares
        # with. A skipped hydrate records nothing, because the Worker runs whatever JAR
        # its retained set holds. The write is guarded as the clear is.
        #
        # A read or write that raises (a database error) sends no start either, and
        # each caller handles it as a failure before the send. ``__call__`` reverts its
        # intent, if it is still this start's. ``place_and_start`` keeps its assignment:
        # its hydrate succeeded, so once the reconciler's grace lapses, and while this
        # Worker is connected, the reconciler re-sends the start here, without a second
        # hydrate if the store has not moved past the generation recorded above.
        # ``redispatch_start`` reverts nothing.
        async with self.uow:
            await self.uow.servers.lock(server_id)
            current = await self.uow.servers.get_by_id(server_id)
            # The server's pack, for the seed below. The assignment cannot change
            # before the start goes out: an assign or an unassign needs the server
            # at rest and released.
            pack = await read_assigned_resource_pack(
                self.uow, server_id=server_id, public_base_url=self.public_base_url
            )
            if current is not None and self._still_owns(
                current, worker_id, stop_intent_count
            ):
                await self.uow.servers.clear_awaiting_hydrate(
                    server_id, worker_id, updated_at=current.updated_at
                )
                served = current.config.get(JAR_KEY_CONFIG_FIELD)
                if (
                    not skip_hydrate
                    and isinstance(served, str)
                    and served != current.config.get(JAR_DELIVERED_CONFIG_FIELD)
                ):
                    await self.uow.servers.record_delivered_jar(
                        server_id, worker_id, served, updated_at=current.updated_at
                    )
                await self.uow.commit()
        if current is None or not self._still_owns(
            current, worker_id, stop_intent_count
        ):
            raise LifecycleTransitionConflictError(str(server_id.value))
        # No await from here to the enqueue (see above).
        if dispatch is not None:
            dispatch.attempted = True
        # MiB -> bytes for the wire. An unset limit runs under the operator's max; with
        # no max either the wire carries 0, no limit. A stored limit above the max runs
        # at the max, and the operator is told.
        memory_limit_mb = effective_memory_limit_mb(
            server.config, self.max_memory_limit_mb
        )
        stored_limit_mb = memory_limit_from_config(server.config)
        if stored_limit_mb is not None and stored_limit_mb != memory_limit_mb:
            _LOG.warning(
                "server %s stores a memory limit of %s MiB, above the operator's "
                "memory_limit.max_mb of %s MiB; it starts at %s MiB",
                server_id.value,
                stored_limit_mb,
                self.max_memory_limit_mb,
                memory_limit_mb,
            )
        memory_limit_bytes = (
            memory_limit_mb * 1024 * 1024 if memory_limit_mb is not None else 0
        )
        # Unset -> 0, so the Worker driver applies its default CPU weight.
        cpu_millis = cpu_allocation_from_config(server.config) or 0
        # The server.properties seed, from the row's assigned game port, a fresh
        # RCON password and the server's pack. The Worker applies it before the
        # launch: whole when the working set has none, and as its port, RCON and
        # resource-pack lines over an existing file, so the server binds the row's
        # port, the password rotates, and the pack keys are the assignment's, the
        # URL on the current public base URL, or gone when no pack is assigned. A
        # row with no assigned port has nothing to seed.
        seed = (
            start_properties_seed(
                game_port=current.game_port,
                rcon_password=self.token_generator(),
                resource_pack=pack,
            )
            if current.game_port is not None
            else b""
        )
        # Noted as it is enqueued, for a stop convergence to see.
        self.stop_intents.start_sent(server_id)
        # The Worker may hold a working set again once it runs this start, even one
        # whose launch fails without a report.
        self.nothing_held.forget(server_id)
        try:
            outcome = await self.control_plane.start(
                worker_id=worker_id,
                server_id=server_id,
                server_type=server.server_type,
                jar_relpath=_DEFAULT_JAR_RELPATH,
                minecraft_version=server.mc_version,
                memory_limit_bytes=memory_limit_bytes,
                cpu_millis=cpu_millis,
                edits=owed.carried(worker_id, hydrates=not skip_hydrate),
                server_properties_seed=seed,
            )
        except WorkerUnavailableError:
            if not skip_hydrate:
                await _record_unanswered_launch(self.uow, server_id, worker_id, owed)
            raise
        if skip_hydrate and is_working_set_absent_refusal(outcome):
            # The Worker refused the start because the working set this launch was told
            # to reuse is not on its disk. That refusal is the only launch-time evidence
            # that the held-working-set inventory is wrong: every input to it is true
            # of the moment it was taken, and none of them re-checks at launch. Replay
            # the launch WITH the hydrate that was skipped: the hydrate rebuilds the
            # working set from the authoritative store AND re-records what the Worker
            # now holds, so the stale entry corrects itself.
            #
            # Recursing is bounded at one extra attempt: the replay passes
            # skip_hydrate=False, so a refusal on it falls through as an ordinary
            # failure.
            #
            # ``dispatch`` is deliberately NOT reset, though the refused start was
            # definitely not applied: a ``WorkerUnavailableError`` from the replay's
            # hydrate then leaves ``__call__`` keeping desired=running and the
            # assignment, for the reconciler to retry against the SAME Worker.
            #
            # The skip cleared the row's ``awaiting_hydrate`` on a proof this refusal
            # has just disproved, so the replay owes the hydrate again until it lands:
            # a refused replay must not leave the Worker's scratch publishable.
            #
            # Log it: a live Worker's scratch was destroyed underneath it, and this
            # line and the Worker's own WARN are what tell the operator.
            _LOG.warning(
                "worker %s refused the start for server %s: it holds no working set "
                "for this id, though the held-working-set inventory said it did. The "
                "scratch was destroyed out of band under a running Worker; "
                "re-launching WITH a full hydrate (%s)",
                worker_id.value,
                server_id.value,
                outcome.message,
            )
            async with self.uow:
                await self.uow.servers.mark_awaiting_hydrate(server_id, worker_id)
                await self.uow.commit()
            return await self._launch(
                server,
                community_id,
                server_id,
                worker_id,
                dispatch,
                skip_hydrate=False,
                stop_intent_count=stop_intent_count,
                owed=owed,
            )
        await _hold_torn_working_set(self.uow, server_id, worker_id, outcome)
        return outcome

    async def _record_running(
        self,
        server: Server,
        worker_id: WorkerId,
        *,
        answered_at: dt.datetime | None,
        actor_id: uuid.UUID | None,
        owe_again: list[PendingGroupSync] | None = None,
    ) -> None:
        """Record observed=running for an instance found live on ``worker_id``.

        The convergence an ``INVALID_STATE`` start or hydrate outcome is owed: the
        Worker performed no transition, so no ``StatusChange`` will come to record
        it. The write asserts the row is still on ``worker_id``.

        It is stamped ``answered_at``, the instant the API read that answer, not when
        it is made: work done in between, such as :meth:`_unmark`'s round trip, could
        otherwise stamp it after a report read since, which it would then overwrite,
        or after the Worker's session ended, whose ``unknown`` it would then outlive.
        An outcome no Worker sent carries no instant and is stamped now.

        ``owe_again`` is passed when the refused step was the hydrate: the marks of the
        files the start regenerated, for a launch that did not happen. The files are
        owed again in this same transaction, as :meth:`_owe_group_files_again` says.

        A write that lands and clears the row's ``awaiting_hydrate`` adopts the
        instance, and records it with ``actor_id`` (:func:`adoption_event`):
        the user whose start this is, or ``None`` for a scheduled start, the
        reconciler's placement and its re-sent start.
        """

        observed_at = self.clock.now() if answered_at is None else answered_at
        async with self.uow:
            # Read under the row's lock, so it is the mark the write clears.
            awaiting_hydrate = await self.uow.servers.lock_awaiting_hydrate(server.id)
            applied = await self.uow.servers.record_observed_state(
                server.id,
                observed_state=ObservedState.RUNNING,
                observed_at=observed_at,
                expected_worker=worker_id,
            )
            if owe_again is not None:
                await self._owe_group_files_again(server.id, owe_again)
            await self.uow.commit()
        if applied and awaiting_hydrate:
            await self.audit.record(adoption_event(server, actor_id))
        # Reflect the observed state on the entity only when the guarded write landed;
        # if a same-instant/fresher write won the freshness guard, leave the as-read
        # fields rather than claim a write that did not happen.
        if applied:
            server.observe(ObservedState.RUNNING, observed_at)
            # The repository write above bypasses the state sink's hook, so the
            # Bedrock tunnel is synced here.
            await self.bedrock_tunnel_sync.sync_observed(
                server_id=server.id,
                worker_id=worker_id,
                bedrock_port=server.bedrock_port,
                running=True,
            )

    async def _record_unknown(
        self,
        server: Server,
        worker_id: WorkerId,
        *,
        owe_again: list[PendingGroupSync],
    ) -> None:
        """Record observed=unknown for a server kept on ``worker_id``.

        The Worker refused the hydrate with an answer that does not rule out an
        instance of the server there, or left it unanswered, and the start keeps the
        server on it. The observed state the row carries was not reported by this
        Worker, which cannot report on a server no record named, so ``unknown`` is
        what the API knows. It also sends both reconciler arms back to this Worker: a
        running intent is retried here (a stale ``running`` would read converged, and
        nothing would retry the start that was never sent), and a stop whose dispatch
        fails is sent again rather than released under that instance on the strength
        of a stale ``stopped``. The write asserts the row is still on ``worker_id``.

        The write is stamped with the placement's instant, the ``updated_at`` of
        the commit that put the row on ``worker_id``, not with now. The row has
        named that Worker since then, so a report it sent during the hydrate's
        round trip has landed already, and the freshness guard keeps that newer fact
        rather than overwrite it, a crash reason included.

        ``owe_again`` is the marks of the files the start regenerated, for a launch
        that did not happen. They are owed again in the same transaction, by the
        rule :meth:`_owe_group_files_again` states for an instance adopted on this
        Worker. That is the instance this Worker may turn out to run, and
        ``redispatch_start`` adopts it without owing anything, so the keep owes
        what that adoption would.
        """

        observed_at = server.updated_at
        async with self.uow:
            applied = await self.uow.servers.record_observed_state(
                server.id,
                observed_state=ObservedState.UNKNOWN,
                observed_at=observed_at,
                expected_worker=worker_id,
            )
            await self._owe_group_files_again(server.id, owe_again)
            await self.uow.commit()
        if applied:
            server.observe(ObservedState.UNKNOWN, observed_at)

    async def _owe_group_files_again(
        self, server_id: ServerId, owe_again: list[PendingGroupSync]
    ) -> None:
        """Owe again the player files a start regenerated for no launch.

        Run inside the caller's unit of work, for an instance of the server on the
        start's Worker that it adopts (:meth:`_record_running`) or may turn out to
        run (:meth:`_record_unknown`). That instance keeps its own working set, and
        its snapshots publish that set's player files over the store. So two sets of
        files are owed: those of the marks the start read (``owe_again``), and every
        file a group manages, since the launch of another instance may have cleared a
        mark this one never applied. A file no group manages is left as the game left
        it. That includes one whose last group was detached or deleted, once the
        mark that change left is cleared: by its own write at rest, by a Files write
        of the file, or by the launch of another instance.
        """

        attached = await self.uow.groups.list_groups_for_server(server_id)
        owed = {mark.kind for mark in owe_again}
        owed |= {group.kind for group in attached}
        for kind in GroupKind:
            if kind in owed:
                await self.uow.groups.mark_sync_pending([server_id], kind)

    async def _generation_before_hydrate(
        self, community_id: CommunityId, server_id: ServerId
    ) -> int | None:
        """Read the store generation a pending hydrate will serve at least.

        ``None`` when Storage could not be read: skipping the held-inventory refresh
        only costs the next start a hydrate it may not have needed, so a transient
        read failure must not fail the start.
        """

        try:
            stamp = await self.store_generation.current_stamp(
                community_id=community_id, server_id=server_id
            )
        except Exception:
            _LOG.warning(
                "could not read the store generation before hydrating server %s; "
                "the held-working-set inventory keeps its previous value",
                server_id.value,
                exc_info=True,
            )
            return None
        return stamp.generation

    async def _failed_save_worker(
        self, community_id: CommunityId, server: Server
    ) -> WorkerId | None:
        """The Worker a start should prefer for the newer working set it holds.

        A stop released without its final snapshot left a working set newer than the
        store's on the Worker its record names. Returns that Worker when a start there
        would skip the hydrate and run that working set, by the test the skip-hydrate
        decision uses. Once a store write since, such as a file edit at rest or the
        owed player-group files a start writes before it places, has moved the store
        past that working set, a start there would hydrate over it, so this returns
        ``None`` and the ranking places the server.
        """

        failure = server.final_snapshot_failure
        if failure is None:
            return None
        store = await self.store_generation.current_stamp(
            community_id=community_id, server_id=server.id
        )
        if not self.control_plane.holds_fresh_working_set(
            worker_id=failure.worker_id, server_id=server.id, store=store
        ):
            return None
        return failure.worker_id

    async def _place(
        self, server: Server, *, preferred_worker_id: WorkerId | None = None
    ) -> WorkerId:
        """Place ``server`` with commit-based resource awareness.

        Passes the declared resources of the servers already running on each Worker,
        with this server's own memory request, so placement can avoid grossly
        oversubscribing a host's advertised memory.

        A pinned server is placed only on its Worker. An unpinned server is placed
        on ``preferred_worker_id`` when that Worker can take it. Raises
        :class:`NoEligibleWorkerError` when no Worker can take an unpinned
        server, and :class:`PinnedWorkerUnavailableError` when the pinned one
        cannot; neither reserves anything.
        """

        committed = committed_resources_by_worker(
            await self.uow.servers.list_desired_running_assigned()
        )
        placed = await self.control_plane.place(
            server_id=server.id,
            memory_limit_mb=effective_memory_limit_mb(
                server.config, self.max_memory_limit_mb
            ),
            committed_by_worker=committed,
            pinned_worker_id=server.pinned_worker_id,
            preferred_worker_id=preferred_worker_id,
        )
        if isinstance(placed, NoWorkerState):
            raise NoEligibleWorkerError(str(server.id.value), worker_state=placed)
        if isinstance(placed, PinnedWorkerState):
            raise PinnedWorkerUnavailableError(
                str(server.id.value), worker_state=placed
            )
        return placed

    async def _load_startable(
        self, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        """The server, for a start of it; raises the refusal when it must not start.

        Called under the lifecycle lock and inside the unit of work.
        """

        server = await load_server(self.uow, community_id, server_id)
        owed = await unfinished(self.uow, server)
        if owed is Unfinished.CREATION:
            # A create seed or import that failed or was interrupted: the working set
            # is only what it wrote, so a hydrate would launch that. Every other
            # start path needs desired=running, which only a start's flip sets, so
            # this is the one check.
            raise ServerCreationIncompleteError(str(server_id.value))
        if server.deletion_incomplete:
            # A delete got past its prune and the row stayed: the working set is only
            # the kept final.tar.gz, and a launch would make a new one that the
            # retried delete packs over it.
            raise ServerPartlyDeletedError(str(server_id.value))
        if server.working_set_torn_worker_id is not None:
            # A Worker holds the working set torn: it would refuse the launch, and
            # another Worker would boot the store's copy and leave the set behind.
            # Refused whatever the server's pin, before anything is written or
            # placed. A mark written after this read is met at the flip.
            raise WorkingSetTornError(str(server_id.value))
        if server.desired_state is DesiredState.RUNNING:
            raise InvalidLifecycleTransitionError(str(server_id.value))
        if server.assigned_worker_id is not None:
            # A stop still holds the assignment for its final snapshot. Refuse now,
            # with the conflict the flip's unassigned-only compare-and-set would
            # answer, instead of carrying on to it: the snapshot's deferred clear
            # takes no lifecycle lock, so it can release the row before the
            # compare-and-set, which would then succeed for a start that skipped the
            # owed player-file regeneration, launching the stale file.
            raise LifecycleTransitionConflictError(str(server_id.value))
        if owed is Unfinished.STEPS:
            # A restore or a plugin change left its steps since the start ran the
            # ones it found: the files are not what the server is meant to launch.
            raise WorkingSetSeedFailedError(str(server_id.value))
        return server

    async def _load_orphan(
        self, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        """The server, for the reconciler to place; raises when it must not be."""

        server = await load_server(self.uow, community_id, server_id)
        if (
            server.desired_state is not DesiredState.RUNNING
            or server.assigned_worker_id is not None
        ):
            # Not an orphan (already assigned, or no longer desired-running): nothing
            # to reconcile.
            raise InvalidLifecycleTransitionError(str(server_id.value))
        if server.working_set_torn_worker_id is not None:
            # Held until a platform admin clears it, as in ``_load_startable``. The
            # reconciler selects no marked row; this covers a mark written since it
            # read the row, and the flip covers one written after this read.
            raise WorkingSetTornError(str(server_id.value))
        return server

    async def _check_eula(self, community_id: CommunityId, server_id: ServerId) -> None:
        """Verify the server reads eula.txt as accepted; raise if missing or unsigned.

        The file is read as the server reads it (:func:`eula_accepted`).
        """

        try:
            content = await self.file_store.read_file(
                community_id=community_id,
                server_id=server_id,
                rel_path="eula.txt",
            )
        except ServerFileNotFoundError as exc:
            raise EulaNotAcceptedError(str(server_id.value)) from exc
        if not eula_accepted(content):
            raise EulaNotAcceptedError(str(server_id.value))

    async def _ensure_jar(self, server: Server) -> ProvisionedJar:
        """Ensure the resolved JAR is pooled; return its content key (FR-VER-3).

        Reuses the recorded content key (``config[JAR_KEY_CONFIG_FIELD]``) and source
        fingerprint (``config[JAR_SOURCE_CONFIG_FIELD]``) to skip a re-download when
        the upstream build has not changed.
        """

        known_key = server.config.get(JAR_KEY_CONFIG_FIELD)
        known_source = server.config.get(JAR_SOURCE_CONFIG_FIELD)
        return await self.jar_provisioner.ensure(
            server_type=server.server_type.value,
            version=server.mc_version,
            known_key=known_key if isinstance(known_key, str) else None,
            known_source=known_source if isinstance(known_source, str) else None,
        )

    def _still_owns(
        self, server: Server, worker_id: WorkerId, stop_intent_count: int
    ) -> bool:
        """Whether ``server`` still holds the intent of one start.

        That start placed the server on ``worker_id`` and read
        ``stop_intent_count`` before its intent existed. An unchanged count means
        nothing in this process has withdrawn that intent since, and the row shows
        the intent still in place.
        """

        return (
            server.desired_state is DesiredState.RUNNING
            and server.assigned_worker_id == worker_id
            and self.stop_intents.current(server.id) == stop_intent_count
        )

    async def _unmark(
        self, marked: Server, worker_id: WorkerId, stop_intent_count: int
    ) -> None:
        """Put back the mark a re-sent start set, for a hydrate that changed nothing.

        ``redispatch_start`` marks the row ``awaiting_hydrate`` before its wait. When
        its hydrate was not sent, the Worker refused it before the pull, or the Worker
        said its transfer failed before the swap, the Worker's working set is the one
        the row described before the mark, so the row goes back to that. ``marked`` is
        the row as the start read it when its mark changed it.

        The clear lands only while the mark is still this start's: while the row is as
        the start marked it, or while the one stop or drain that withdrew the start's
        intent holds it for its final snapshot. That stop or drain is the only
        withdrawal since (the count moved exactly once), and the row still carries the
        ``updated_at`` its flip wrote, which its bump recorded. Any other row may carry
        a newer placement on this Worker, made after a release, whose own hydrate has
        not landed, and its mark stays. That includes a newer placement a second stop
        has just stopped: its flip is visible before its commit returns and it bumps,
        but it wrote a stamp of its own.

        This is best effort for a stop: the stop reads the mark for its final
        snapshot once the Worker has answered it, which can come before the wait
        that the stop interrupted has ended.
        """

        server_id = marked.id
        async with self.uow:
            current = await self.uow.servers.get_by_id(server_id)
            if current is None or current.assigned_worker_id != worker_id:
                return
            held_by_its_stop = (
                current.desired_state is DesiredState.STOPPED
                and self.stop_intents.current(server_id) == stop_intent_count + 1
                and self.stop_intents.flipped_at(server_id) == current.updated_at
            )
            if current.updated_at != marked.updated_at and not held_by_its_stop:
                return
            await self.uow.servers.clear_awaiting_hydrate(
                server_id, worker_id, updated_at=current.updated_at
            )
            await self.uow.commit()

    async def _compensate(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        *,
        stop_intent_count: int,
        original: Exception,
    ) -> None:
        """Revert the committed start intent after a failed dispatch.

        Only this start's own intent is reverted. While the start hydrated, a stop may
        have released the row and a newer start placed it again, on this Worker or
        another, and sent its start. Reverting that intent would leave the newer
        instance under a stopped, unassigned row, and the placement load wrong: the
        decrement would drop the newer start's entry on this Worker, or leave its
        entry on another Worker counted for a row that no longer runs. So the revert
        runs only while :meth:`_still_owns` holds. Otherwise the newer transition owns
        the row and its load, and both are left alone.

        The check, the write and the load decrement run under the server's
        start-intent lock, so no newer intent can land in between
        (``start_intent_lock.py``, which says why it is not the lifecycle lock). A stop
        takes no such lock, but it only withdraws: one that lands in between moves the
        row out of running, and the compare-and-set below then matches nothing. A
        count that has already moved skips the revert without taking any lock: nothing
        of this start's is left to undo.

        Placement-load decrement (symmetric with StartServer's increment): decrement
        **iff** the revert compare-and-set actually reverted the row. If the CAS
        matched no row, a concurrent transition (e.g. a stop) already moved the state
        out of running, or the row off this start's Worker, and owns the decrement;
        decrementing here too would drive the count below the true running tally. If
        the compensation commit itself errors the DB state is unknown, so we do
        **not** decrement and log loudly: the reconnect assignment rebuild reconciles
        the count from the authoritative tally. It still bumps, as a stop does: the
        commit may have landed. Once the commit has returned, the row is released and
        the decrement stands, even if the unit of work's exit (its rollback and close)
        then raises or is cancelled: the decrement runs before that exit.

        If the compensation itself fails, the original dispatch failure
        (``original``) must not be masked: we log both errors explicitly and
        re-raise the compensation error chained from the original (the record is
        left diverged, which the reconciler later detects).
        """

        if self.stop_intents.current(server_id) != stop_intent_count:
            return
        reverted = False
        released = False
        try:
            async with self.start_intent_lock.hold(server_id), self.uow:
                server = await self.uow.servers.get_by_id(server_id)
                if (
                    server is not None
                    and server.community_id == community_id
                    and self._still_owns(server, worker_id, stop_intent_count)
                ):
                    server.desired_state = DesiredState.STOPPED
                    server.assigned_worker_id = None
                    server.updated_at = self.clock.now()
                    reverted = await self.uow.servers.update_lifecycle(
                        server,
                        expected_from=DesiredState.RUNNING,
                        expected_assigned_worker_id=worker_id,
                    )
                    # Withdrawn, so it bumps like a stop: a re-sent start of this same
                    # intent that has not sent yet sees it. The revert sends no stop,
                    # so one already sent is not caught. It bumps when the commit
                    # raises too, as a stop does: the commit may have landed.
                    try:
                        await self.uow.commit()
                    finally:
                        if reverted:
                            self.stop_intents.bump(server_id)
                    # Still under the lock, as the commit returns: a newer start
                    # queued on it confirms its own placement only after this, so
                    # the decrement cannot drop the newer start's entry.
                    if reverted:
                        self.control_plane.decrement_assignment(
                            worker_id=worker_id, server_id=server_id
                        )
                        released = True
        except Exception as compensation_error:
            _LOG.error(
                "failed to compensate start intent after a failed dispatch; %s "
                "(original dispatch failure: %r)",
                "the server record was released, but closing its unit of work failed"
                if released
                else "the server record is left with desired=running",
                original,
                exc_info=compensation_error,
            )
            raise compensation_error from original

    async def _unassign(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        *,
        stop_intent_count: int,
        original: Exception,
    ) -> None:
        """Undo only the assignment after a failed PRE-DISPATCH orphan placement.

        Called by ``place_and_start`` only when the failure happened BEFORE the start
        command was sent (a failed hydrate, but not one refused ``INVALID_STATE``,
        which proves a live instance, nor one whose refusal or missing answer leaves
        an instance possible): no start ever reached a Worker, so clearing the
        assignment to let a later tick re-place elsewhere cannot double-start. A
        post-dispatch failure does NOT call this: the assignment must stick for a
        same-Worker redispatch.

        Unlike :meth:`_compensate`, the desired state is **left running**: the
        running intent is authoritative and was not created by this reconcile path.
        We clear the assignment (and decrement its load iff the revert matched) so a
        later tick places the server again.

        Only this placement's own assignment is undone, under the start-intent
        lock, by the same rule as :meth:`_compensate`. A stop and a newer start on
        this same Worker leave the row looking as this placement left it, and
        clearing that start's assignment would let a later tick place a second
        instance elsewhere while the first runs.

        A failed unassign-commit is benign: it is logged (not masked) and the row is
        left assigned + desired=running, so the next tick takes the
        ``redispatch_start`` path to the SAME Worker, which is safe. We do not
        decrement the load in that case (the DB state is unknown; the reconnect
        rebuild reconciles it). Once the commit has returned, the decrement stands
        even if the unit of work's exit then fails, as in :meth:`_compensate`.
        """

        if self.stop_intents.current(server_id) != stop_intent_count:
            return
        reverted = False
        released = False
        try:
            async with self.start_intent_lock.hold(server_id), self.uow:
                server = await self.uow.servers.get_by_id(server_id)
                if (
                    server is not None
                    and server.community_id == community_id
                    and self._still_owns(server, worker_id, stop_intent_count)
                ):
                    server.assigned_worker_id = None
                    server.updated_at = self.clock.now()
                    reverted = await self.uow.servers.update_lifecycle(
                        server,
                        expected_from=DesiredState.RUNNING,
                        expected_assigned_worker_id=worker_id,
                    )
                    # Withdrawn, so it bumps as ``_compensate`` does, also when the
                    # commit raises, with the same limit.
                    try:
                        await self.uow.commit()
                    finally:
                        if reverted:
                            self.stop_intents.bump(server_id)
                    # Under the lock, as in ``_compensate``.
                    if reverted:
                        self.control_plane.decrement_assignment(
                            worker_id=worker_id, server_id=server_id
                        )
                        released = True
        except Exception as compensation_error:
            _LOG.error(
                "failed to undo orphan re-placement after a failed dispatch; %s "
                "(original dispatch failure: %r)",
                "the server record was unassigned, but closing its unit of work failed"
                if released
                else "the server record is left assigned",
                original,
                exc_info=compensation_error,
            )
            raise compensation_error from original


@dataclass(frozen=True)
class StopServer:
    """Stop a running server (server:stop, FR-SRV-2).

    Graceful by default; with ``force`` the Worker skips the flush and the RCON
    stop. The rest of the flow (desired flip, placement-load decrement, final
    snapshot, unassign) is identical.

    No compensation on a failed dispatch. A failed stop may still take effect:
    ``BUSY`` leaves the outcome unknown, ``INTERNAL`` can leave an orphan that
    terminates moments later, and a timeout/disconnect may already have been applied
    (``SERVER_NOT_FOUND`` is the success path below, not a failure). An ``EXPIRED``
    stop was never applied, but the operator's intent holds for it too. So
    ``desired_state=stopped`` stands and the reconciler's ``redispatch_stop`` owns
    convergence. Reverting it to ``desired=running`` would do active harm: the row
    would match the reconciler's start rule as soon as ``observed`` became
    stopped/crashed/unknown, and resurrect the server the operator asked to stop.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    clock: Clock
    # Where a failed final snapshot waits for the Worker's uploads of the server
    # that the data plane still commits. Required, so no site can release over such
    # an upload by leaving it out.
    store_generation: StoreGenerationReader
    bedrock_tunnel_sync: BedrockTunnelSync = NullBedrockTunnelSync()
    # Where a settled stop refusal is recorded for the reconciler to read
    # (``stop_dispatch_refusals.py``). Defaulted to a private instance for the call
    # sites that never reach the reconciler; the replay then keeps the full grace.
    stop_refusals: StopDispatchRefusals = field(default_factory=StopDispatchRefusals)
    # Where a finished stop whose write failed is recorded for the reconciler to read,
    # so its replay waits the short grace rather than the full one. Defaulted for the
    # same reason as ``stop_refusals``.
    unrecorded_stops: UnrecordedStops = field(default_factory=UnrecordedStops)
    # Where a write of a final-snapshot refusal whose COMMIT failed is recorded, so
    # the next refused attempt of the server, in time or late, announces the
    # refusal. Process-wide in production, shared with every ReleaseHeldServer, whose
    # release forgets it; defaulted for the same reason as ``stop_refusals``.
    unannounced_refusals: UnannouncedRefusals = field(
        default_factory=UnannouncedRefusals
    )
    # How many final snapshots in a row of a hold met a session end
    # (``final_snapshot_session_ends.py``). Process-wide in production, since the
    # reconciler builds a StopServer per retry; defaulted for the same reason as
    # ``stop_refusals``, and kept so by the late-snapshot sink, which takes no
    # final snapshot.
    final_snapshot_session_ends: FinalSnapshotSessionEnds = field(
        default_factory=FinalSnapshotSessionEnds
    )
    # The per-server exclusion every snapshot-then-release flow holds
    # (``stop_convergence.py``). Process-wide in production; the private default only
    # serves the call sites (unit tests) that never run two flows at once.
    stop_convergence: StopConvergenceGuard = field(default_factory=StopConvergenceGuard)
    # Bumped when this stop withdraws a start intent (``stop_intents.py``), and by a
    # stop convergence before it sends or releases; that convergence also reads from
    # it whether a start sent here may still be launching. Process-wide in
    # production, shared with every StartServer; the private default only serves the
    # call sites that never race a start, the late-snapshot sink among them (its
    # release withdraws nothing).
    stop_intents: StopIntentCounter = field(default_factory=StopIntentCounter)
    # Which Worker holds nothing for each server (``nothing_held.py``): a stale-stop
    # release with the Worker gone records no failure while it names the row's Worker
    # and last report. Process-wide in production, shared with the snapshot scheduler
    # and every StartServer; with the private default the failure is recorded. The
    # late-snapshot sink never reads it.
    nothing_held: NothingHeld = field(default_factory=NothingHeld)
    # When this process's control-plane listener started, and the reconciler's
    # ``grace_seconds``. Until a grace has passed since the start, a Worker that has
    # not registered with this process may only not have yet, so an operator stop
    # does not release its server without the final snapshot. ``None`` (no listener,
    # and the sites that never take an operator's second stop) releases at once.
    listener_started_at: dt.datetime | None = None
    grace_seconds: int = 0

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, force: bool = False
    ) -> Server:
        # A server of another community is not found before the claim: the claim's 409
        # would say that it exists and is converging.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Held from before the desired flip to the release, so a stop that finds
        # another stop convergence in flight for the server refuses (409) without
        # flipping, dispatching or releasing anything.
        with self.stop_convergence.claim(server_id):
            return await self._stop(
                community_id=community_id, server_id=server_id, force=force
            )

    @contextmanager
    def _recording_unwritten_stop(
        self, server_id: ServerId, *, answered_at: dt.datetime | None
    ) -> Iterator[None]:
        """Record a finished stop whose write raises, then re-raise.

        Wrap only a write made while nothing is in flight for the server: the Worker
        has answered the stop or reported the process gone, and no final snapshot of
        it can still be uploading (``unrecorded_stops.py``).

        The record carries ``answered_at``, the instant the API read the Worker's
        answer the write follows, as the observed state converged from that answer is
        stamped. A report read after the answer is then newer than the record, and one
        read before it is not, however long the answer waited to be handled. A write
        that follows no Worker's answer is recorded at the instant it began, not the
        one it raised at. Either way, a Worker that drops after that instant is newer
        than the record, which no longer keeps the short grace: the Worker may be back
        with a working set no final snapshot has taken.
        """

        recorded_at = self.clock.now() if answered_at is None else answered_at
        try:
            yield
        except Exception:
            self.unrecorded_stops.record(server_id, at=recorded_at)
            raise

    async def _stop(
        self, *, community_id: CommunityId, server_id: ServerId, force: bool
    ) -> Server:
        owed: str | None = None
        owed_on_connected_worker = False
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            if server.desired_state is DesiredState.STOPPED:
                # Already a stop intent: the convergence the reconciler runs for
                # this row once its grace lapses, run now.
                owed = stopped_intent_action(server, self.control_plane)
                if owed is None:
                    raise InvalidLifecycleTransitionError(str(server_id.value))
                # The Worker as this stop found it, read with the selection: one
                # that drops before the convergence reads the row again keeps the
                # row, as on the reconciler's path.
                owed_worker = server.assigned_worker_id
                owed_on_connected_worker = (
                    owed_worker is not None
                    and self.control_plane.is_worker_connected(worker_id=owed_worker)
                )
                if (
                    owed_worker is not None
                    and server.final_snapshot_refusal is not None
                    and not owed_on_connected_worker
                ):
                    # Held by a refused final snapshot: the stale-stop arm would
                    # release it without the snapshot it is held for. Only the
                    # Worker's return, the disconnected-Worker grace or
                    # ``ReleaseHeldServer`` releases it. A row with no refusal
                    # recorded is released at once, once no upload of it from that
                    # Worker is in flight and the Worker has had its chance to
                    # re-register (below): the manual move off a Worker that never
                    # returns (CONFIGURATION.md Section 5.6).
                    raise HeldServerWorkerNotConnectedError(str(owed_worker.value))
                if (
                    owed_worker is not None
                    and not owed_on_connected_worker
                    and self.listener_started_at is not None
                    and self.control_plane.worker_offline_since(worker_id=owed_worker)
                    is None
                ):
                    # A Worker this process has never seen: within a grace of the
                    # listener's start it may only not have registered yet, and may
                    # come back with the instance alive. A release now would take
                    # neither a stop nor a final snapshot, so the stop leaves the row
                    # assigned, as the reconciler does.
                    remaining = (
                        self.listener_started_at
                        + dt.timedelta(seconds=self.grace_seconds)
                        - self.clock.now()
                    )
                    if remaining > dt.timedelta(0):
                        raise WorkerNotYetReconnectedError(
                            str(owed_worker.value),
                            retry_after_seconds=max(
                                1, math.ceil(remaining.total_seconds())
                            ),
                        )
            else:
                # ``None`` is a start intent no Worker holds yet, while the
                # reconciler retries its placement. The stop withdraws it all the
                # same; only the dispatch below has nobody to go to.
                worker_id = server.assigned_worker_id
                applied = await _mark_stopped(self.uow, server, at=self.clock.now())
                if not applied:
                    # A concurrent transition already moved the row out of running,
                    # off the Worker it was read on, or onto one: a placement of an
                    # unassigned row. Abort before dispatch or the placement-load
                    # decrement, so the lost race does not double-decrement the count
                    # (FR-SRV-2).
                    raise LifecycleTransitionConflictError(str(server_id.value))
                # Withdrawn: bump as the commit returns, before anything else can
                # await, and when the commit raises too, since it may have landed
                # (``stop_intents.py``).
                # The bump records the stamp the flip wrote (see
                # ``StartServer._unmark``).
                try:
                    await self.uow.commit()
                finally:
                    self.stop_intents.bump(server_id, flipped_at=server.updated_at)
                # Decrement the placement load right after desired flips to stopped:
                # the authoritative tally a reconnect rebuilds it from
                # (running_assignment_ids_for_worker) also counts "servers assigned
                # with desired=running".
                # With no await after the commit returns, and before the unit of
                # work's exit: an exit that raises or is cancelled after the flip
                # committed would otherwise skip it, and the entry would stay counted
                # until a reconnect rebuild. A commit that raises skips it: the flip
                # may not have landed, and the rebuild reconciles the count.
                if worker_id is not None:
                    self.control_plane.decrement_assignment(
                        worker_id=worker_id, server_id=server_id
                    )

        if owed == "redispatch_stop":
            # The same replay the reconciler sends, with the operator's ``force``.
            # The desired flip, and with it the placement-load decrement, already
            # happened on the stop that set this intent, so neither is repeated.
            return await self._redispatch_stop(
                community_id=community_id, server_id=server_id, force=force
            )
        if owed == "clear_stale_assignment":
            return await self._clear_stale_assignment(
                community_id=community_id,
                server_id=server_id,
                worker_connected=owed_on_connected_worker,
                force=force,
            )
        if worker_id is None:
            # Nothing was placed, so there is no Worker to tell and no placement
            # load to drop (a placement's reservation is its own to release). A
            # placement that read the row before this commit expects it running
            # and unassigned, so its compare-and-set now matches nothing and it
            # sends no start.
            return server

        self.stop_refusals.forget(server_id)
        self.unrecorded_stops.forget(server_id)
        outcome = await self.control_plane.stop(
            worker_id=worker_id, server_id=server_id, force=force
        )
        if outcome.success or outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # The Worker ran it, behind any start sent before it.
            self.stop_intents.stop_ran(server_id)
        if outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # The Worker has no live instance to stop (e.g. the process crashed):
            # stopping a not-running server is a no-op, not a failure.
            # The stop intent already landed (desired=stopped committed above), so
            # this is the RELEASE half of the stop path, identical to the one the
            # reconciler's crashed arm runs; see ``_release_after_final_snapshot``. A
            # release kept for a session end still answers the stop, as on a snapshot
            # timeout, and so does one kept for a refused final snapshot.
            with suppress(WorkerUnavailableError, FinalSnapshotRefusedError):
                await self._release_after_final_snapshot(
                    server=server,
                    worker_id=worker_id,
                    community_id=community_id,
                    server_id=server_id,
                    answered_at=outcome.answered_at,
                )
            return server
        if not outcome.success:
            # The Worker answered, so this dispatch is settled: nothing is left in
            # flight for the reconciler's replay to race, and it may run on the short
            # refused-stop grace.
            # Recorded as the answer was read, so a report read after it supersedes
            # the refusal, however long the answer waited.
            self.stop_refusals.record_refusal(
                server_id,
                outcome=outcome,
                at=(
                    self.clock.now()
                    if outcome.answered_at is None
                    else outcome.answered_at
                ),
            )
            if outcome.status is CommandStatus.UNAVAILABLE:
                # The Worker tracks no instance and could not end a container of the
                # server it left, which is why it would refuse the final snapshot
                # UNAVAILABLE too. A row that reads unknown is sent the stop again,
                # never that snapshot, so the stop records the refusal, and the
                # operator may release the server without the snapshot.
                await self._record_final_snapshot_refusal(
                    server,
                    worker_id,
                    FinalSnapshotRefusal.UNAVAILABLE,
                    recorded=server.final_snapshot_refusal,
                )
            raise _dispatch_failure(
                server_id=server_id, kind="StopServer", outcome=outcome
            )
        # The graceful stop returned only once the Worker reported the process
        # gone, so converge observed=stopped, take the final snapshot, THEN clear
        # the assignment. Recording observed=stopped here is safe: a late
        # StatusChange(stopped) from the Worker writes the same stopped state while
        # the final snapshot holds the assignment, and once the clear releases it, is
        # dropped by the sink's ownership guard
        # (``ServersServerStateSink.record_observed_state``). The stop is done, so a
        # release kept because the final snapshot met a session end still answers with
        # the server stopped and assigned, as on a snapshot timeout, and so does one
        # kept because the Worker refused the snapshot.
        with suppress(WorkerUnavailableError, FinalSnapshotRefusedError):
            await self._record_stopped_then_final_snapshot(
                server=server,
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                answered_at=outcome.answered_at,
            )
        return server

    async def _record_stopped_then_final_snapshot(
        self,
        *,
        server: Server,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        answered_at: dt.datetime | None,
    ) -> None:
        """Converge observed=stopped, snapshot, then DELAY the unassign.

        Shared by ``__call__`` and ``redispatch_stop`` so BOTH confirmed-stop call
        sites take the identical sequence. The unassign is held until the final
        snapshot SETTLES, so a start that races the in-flight snapshot finds the
        assignment still set and its unassigned-only compare-and-set 409s. It cannot
        re-place the server on a DIFFERENT Worker whose hydrate would pull store
        generation N while the final (would-be N+1) snapshot is still uploading.

        The clear-vs-HOLD decision keys on what became of the snapshot:

        * SESSION END (``not_connected``, ``upload_may_be_live`` False: the Worker's
          session ended before or while the snapshot ran, or a fast reconnect retired
          it, so the Worker sends nothing more of it, though the data plane may still
          commit a body of it that it holds, which a later release of the row waits
          for unless the snapshot it takes publishes or finds no working set): the
          clear is SKIPPED, and ``_final_snapshot`` raises. The Worker may still hold
          the working set and be back seconds later. Releasing would orphan that set
          in its retained scratch while a start placed the server from the older
          store. The reconciler's stale-stop arm takes the snapshot once the Worker is
          back, or releases the row a grace after the drop. A stop sent by
          ``__call__`` still answers, with the server stopped and assigned;
          ``redispatch_stop`` raises, so the reconciler counts the failed attempt.
        * TIMEOUT (``upload_may_be_live`` True: the Worker's session is healthy and
          the API deadline only abandoned the pending future; the proto has no
          command-cancel, so the Worker may still publish late): the clear is SKIPPED.
          Clearing here would release the row while the upload is still in flight. With
          ``grace_seconds > snapshot_timeout_seconds``, an upload that finishes within
          that margin lands while the row is STILL HELD, so the late publish succeeds,
          and the next start hydrates the captured generation.
        * FAILED while the data plane still commits its upload (``upload_may_be_live``
          True): the clear is SKIPPED, as on a timeout. ``_final_snapshot`` waits for
          that upload out of the snapshot budget first, so this is a commit that
          outlasted it. The Worker has answered, so no late result follows: the
          stale-stop arm takes the snapshot again.
        * REFUSED ``BUSY`` or ``UNAVAILABLE``: the clear is SKIPPED, and
          ``_final_snapshot`` raises :class:`FinalSnapshotRefusedError`. The Worker
          packed nothing and still holds the working set the snapshot owes, so
          releasing would lose it to a start elsewhere or an at-rest write. The row
          records the refusal and the reconciler's stale-stop arm retries the
          snapshot. As on a session end, ``__call__`` still answers and
          ``redispatch_stop`` raises.

        On CANCELLATION of the task at the snapshot await (by whatever cancels it: a
        client disconnect does not, on the shipped server stack) the clear is likewise
        SKIPPED: the dispatched snapshot keeps uploading on the Worker. The
        ``CancelledError`` propagates past the clear, leaving the row at (stopped,
        stopped, assigned).

        After a timeout or a cancellation the dispatch discarded its pending future,
        so the Worker's late ``CommandResult``, once the upload settles, releases the
        hold via the late-snapshot sink, except a failure that finds an upload of the
        server from that Worker still in flight on the data plane, which releases
        nothing. The reconciler's stale-stop arm (``clear_stale_assignment``) is the
        backstop, recovering the row once the grace window lapses.
        """

        # Stamped as the Worker's answer was read, as ``_record_running`` is.
        observed_at = self.clock.now() if answered_at is None else answered_at
        # The Worker confirmed the stop and no final snapshot has been dispatched
        # yet, so nothing is in flight if this write fails.
        with self._recording_unwritten_stop(server_id, answered_at=answered_at):
            async with self.uow:
                applied = await self.uow.servers.record_observed_state(
                    server_id,
                    observed_state=ObservedState.STOPPED,
                    observed_at=observed_at,
                    unassign=False,
                    expected_worker=worker_id,
                )
                await self.uow.commit()
        # Mutate the entity only when the write landed; if the freshness guard dropped
        # it, leave the observed fields as-read.
        if applied:
            server.observe(ObservedState.STOPPED, observed_at)
            # Close the Bedrock tunnel.
            await self.bedrock_tunnel_sync.sync_observed(
                server_id=server_id,
                worker_id=worker_id,
                bedrock_port=server.bedrock_port,
                running=False,
            )
        # Final snapshot AFTER the process has exited and BEFORE the unassign, so the
        # captured working set is quiescent (FR-DATA-4, FR-DATA-7).
        #
        # ``_final_snapshot`` returns normally on success, on a failed snapshot, and
        # on a dispatch TIMEOUT, reporting ``upload_may_be_live`` for the timeout, and
        # for a failure whose upload the data plane still commits; the clear is SKIPPED
        # on those two. A cancellation, a session end and a refusal that keeps the
        # Worker propagate OUT of it and skip the clear too. The clear is independently
        # CAS-guarded (``clear_assignment_after_final_snapshot`` matches only a still
        # desired=stopped row still assigned to this Worker), so it is run regardless of
        # ``applied``: a dropped observed write need not hold the row for a full grace.
        snapshot = await self._final_snapshot(server=server, worker_id=worker_id)
        # Unlike ``_release_after_final_snapshot``, this clear is NOT gated on the
        # convergence having landed (``at_rest_under_us``). The clear's CAS does not
        # screen ``observed``, so on a convergence the freshness guard dropped, with a
        # winning row that read ``running``, it would strand (stopped, running,
        # unassigned): not ``is_at_rest()`` and skipped by the reconciler. What rules
        # that out here is the CONFIRMED stop: the Worker just reported a terminal
        # ``stopped``, and with a single sender per stream it follows the ``running``
        # it trailed. That it precedes the final snapshot's ``CommandResult`` rests on
        # timing, not on order: the sender selects across the events and results
        # channels (worker/internal/domain/session/session.go). The Worker queues
        # ``stopped`` before it answers the stop, and the snapshot is dispatched only
        # once the API has read that answer, so ``stopped`` has a round trip and the
        # snapshot's run to be sent first. Read first, it is committed by the API's
        # strictly sequential ``_process_inbound`` (fleet/adapters/grpc_server.py)
        # before ``_final_snapshot`` resolves, and no backlogged ``running`` can win
        # the freshness compare after it. The SERVER_NOT_FOUND paths cannot rely on
        # this: the crash event may have been lost, so a backlogged ``running`` can
        # still sink and win, and they gate.
        if not snapshot.upload_may_be_live:
            # Shielded through the guard, so a cancelled caller's release keeps the
            # server in flight until it lands.
            await self.stop_convergence.shield(
                server_id,
                self._clear_held_assignment(server, worker_id, server_id, snapshot),
            )

    async def _release_after_final_snapshot(
        self,
        *,
        server: Server,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        answered_at: dt.datetime | None,
    ) -> None:
        """Release a stop the Worker answered ``SERVER_NOT_FOUND``.

        Shared by ``__call__`` and ``redispatch_stop``. ``SERVER_NOT_FOUND`` is
        precisely what a Worker answers for a CRASHED instance (it drops it from its
        instance map), so this is the ordinary answer when an operator stops an
        already-crashed server.

        **The snapshot is owed.** The Worker's retained scratch still holds the
        crash-window working set, since it is GC'd only after a snapshot of the set
        at rest PUBLISHES, and a crashed id takes the Worker's at-rest snapshot branch.
        Releasing without it would discard everything since the last periodic
        snapshot.

        **``observed`` is preserved only for ``crashed``.** The crash is the truth
        about why the server is down and what the operator sees (the shape
        ``(stopped, crashed, unassigned)`` is at rest, startable, and claimed by no
        reconciler arm). Everything else converges to ``stopped``: a lost crash event
        leaves the row reading ``running`` when this answer arrives, and preserving
        THAT would leave ``(stopped, running, unassigned)``, which is not
        ``is_at_rest()`` and matched by no reconciler arm, a permanent wedge. The
        decision is taken from a read INSIDE the write transaction (the crash may have
        landed while the stop was in flight) and carries the same ownership assertion
        the convergence write does, so a row a racing start re-placed is left alone by
        both arms.

        Ordering is the graceful path's: snapshot BEFORE the guarded clear. The
        assignment is HELD in the cases ``_record_stopped_then_final_snapshot``
        lists. Any other snapshot FAILURE still releases: the server is down and the
        operator's stop succeeded; ``_final_snapshot`` logs publication as unconfirmed
        and names the cross-worker exposure, and the release records it on the row.

        The release is additionally gated on this call having established the row is
        at rest (``at_rest_under_us`` below). The confirmed-stop path runs its clear
        unconditionally: there the dropped-write case can only have been beaten by a
        report of a process the Worker just confirmed dead, while here it can be a
        lost-crash-event ``running``.
        """

        # ``at_rest_under_us``: whether this call established that the row reads an
        # at-rest observed state under OUR worker: it converged observed=stopped, or
        # it deliberately left an already-at-rest ``crashed``. It gates the release: a
        # convergence write the freshness guard dropped leaves ``observed`` at whatever
        # the fresher report said, and releasing then could strand (stopped, running,
        # unassigned). A held row stays assigned, so the reconciler still converges it.
        # Stamped as the Worker's answer was read, as ``_record_running`` is.
        observed_at = self.clock.now() if answered_at is None else answered_at
        # The Worker answered that no instance remains, and no final snapshot has been
        # dispatched yet, so nothing is in flight if this write fails.
        with self._recording_unwritten_stop(server_id, answered_at=answered_at):
            async with self.uow:
                current = await self.uow.servers.get_by_id(server_id)
                if (
                    current is not None
                    and current.assigned_worker_id == worker_id
                    and current.observed_state is ObservedState.CRASHED
                ):
                    # Leave the crash standing; the guarded clear below releases the row
                    # without touching ``observed`` at all. Reflect the row we just read
                    # onto the returned entity, for a crash that landed after this stop
                    # loaded the server.
                    applied = False
                    at_rest_under_us = True
                    server.observed_state = current.observed_state
                    server.observed_at = current.observed_at
                    server.crash_reason = current.crash_reason
                    server.crash_detail = current.crash_detail
                else:
                    applied = await self.uow.servers.record_observed_state(
                        server_id,
                        observed_state=ObservedState.STOPPED,
                        observed_at=observed_at,
                        # The unassign is DEFERRED to after the snapshot.
                        unassign=False,
                        expected_worker=worker_id,
                    )
                    at_rest_under_us = applied
                await self.uow.commit()
        # Mutate the entity only when the write landed; if the freshness guard or the
        # ownership assertion dropped it, leave the observed fields as-read.
        if applied:
            server.observe(ObservedState.STOPPED, observed_at)
        if at_rest_under_us:
            # Close the Bedrock tunnel on both arms: the process is gone either way, and
            # the call is idempotent. The gate also carries the ownership condition both
            # arms take, so a row a racing start re-placed does not have the NEW
            # placement's tunnel torn down.
            await self.bedrock_tunnel_sync.sync_observed(
                server_id=server_id,
                worker_id=worker_id,
                bedrock_port=server.bedrock_port,
                running=False,
            )
        snapshot = await self._final_snapshot(server=server, worker_id=worker_id)
        if at_rest_under_us and not snapshot.upload_may_be_live:
            # Shielded through the guard, so a cancelled caller's release keeps the
            # server in flight until it lands.
            await self.stop_convergence.shield(
                server_id,
                self._clear_held_assignment(server, worker_id, server_id, snapshot),
            )

    async def _clear_held_assignment(
        self,
        server: Server,
        worker_id: WorkerId,
        server_id: ServerId,
        snapshot: _FinalSnapshot,
    ) -> None:
        """Release the assignment held across the final snapshot.

        Guarded so it only clears OUR still-held assignment: a start cannot have
        re-placed during the window (its unassigned-only CAS saw the held
        assignment), so the guard normally matches; it makes the clear a no-op rather
        than a clobber if the row moved by any other path. What became of the
        snapshot is recorded with the release.
        """

        # The final snapshot has settled, so nothing is in flight if this write fails.
        with self._recording_unwritten_stop(
            server_id, answered_at=snapshot.answered_at
        ):
            async with self.uow:
                cleared = await self.uow.servers.clear_assignment_after_final_snapshot(
                    server_id, worker_id
                )
                if cleared:
                    await _record_final_snapshot(self.uow, server, worker_id, snapshot)
                await self.uow.commit()
        if cleared:
            _reflect_release(server, snapshot)
            self.unannounced_refusals.forget(server_id)
            # Close the Bedrock tunnel with the release. The stop closed it already
            # when its own write landed, but a later-stamped report, such as the
            # unknown written when the Worker's session ended, may have won over it.
            await self.bedrock_tunnel_sync.sync_observed(
                server_id=server_id,
                worker_id=worker_id,
                bedrock_port=server.bedrock_port,
                running=False,
            )

    async def _final_snapshot(
        self, *, server: Server, worker_id: WorkerId
    ) -> _FinalSnapshot:
        """Capture the working set of a server whose process is gone.

        Shared by three releases of a stopped server: after a confirmed stop, after a
        stop the Worker answered ``SERVER_NOT_FOUND``, and of a stale assignment whose
        Worker is connected and whose process is gone. The set is at rest on all of
        them, whether the process exited on command or died.

        A snapshot failure is logged, not raised: the stop itself already succeeded
        and the server is down. A session end and a refusal that keeps the Worker
        are the exceptions, below. The failure is logged at ERROR: no
        periodic-snapshot or reconciler retry follows a release. A failed result
        carries no publication receipt, so publication is unconfirmed; a later
        cross-worker re-placement may lose progression since the last periodic
        snapshot. An operator can inspect authoritative Storage's current snapshot
        before recovery (see CONTROL_PLANE.md Section 5.1). The Worker's
        working_set_absent refusal logs at INFO instead: the Worker holds no working
        set for the id at all.

        Returns what became of it. ``upload_may_be_live`` is ``True`` when the
        snapshot dispatch TIMED OUT: the Worker's session is healthy and the transfer
        may still be uploading, so the caller must HOLD the assignment. It is
        ``True`` too for a failed snapshot whose upload the data plane still commits
        once the rest of the snapshot budget has run out
        (``_unless_upload_in_flight``). It is ``False`` for success and for any other
        failed snapshot, including one the API could not send at all (no data-plane
        URL), which says nothing about the Worker, so clearing is safe. With it comes
        the instant the API read the snapshot's answer, for the caller's release to
        record if its write fails, and whether the snapshot published or how it
        failed, for that release to write on the row. A failed one is on the row with
        its release or not at all: if the release fails, the row stays held, and the
        snapshot is taken again.

        A Worker whose session ended re-raises the ``WorkerUnavailableError``
        (``not_connected``) instead: at dispatch, in flight, or retired by a fast
        reconnect that left the Worker connected on a new session. The Worker may still
        hold the working set and be back within the disconnected-Worker grace, so
        every caller keeps the assignment for the reconciler's stale-stop arm. It
        takes the snapshot once the Worker is back, or releases the row a grace after
        the drop. After such a fast reconnect the stop is also recorded for the
        reconciler, which retries on the short grace (``unrecorded_stops.py``). A drop
        the API saw is never recorded: its row waits a full grace from the drop.

        The hold has no bound, so a Worker that comes back but loses its session at
        every final snapshot would keep the row held with only logs to say so. The
        session ends in a row of one hold are counted
        (``final_snapshot_session_ends``), and any other end of the snapshot
        forgets the count. At ``_SESSION_ENDS_RECORDED_AT`` the row records it
        (``final_snapshot_failure`` = ``session_ended``), once per hold, and stays
        held. Its release replaces or clears that record.

        A snapshot the Worker refuses ``BUSY`` or ``UNAVAILABLE``
        (``_FINAL_SNAPSHOT_REFUSALS_KEEPING_THE_WORKER``) raises
        :class:`FinalSnapshotRefusedError` instead, after one WARNING and no ERROR.
        The Worker still holds the working set this snapshot owes, so every caller
        keeps the assignment, and the row records the refusal
        (``final_snapshot_refusal``). The refusal is also recorded for the reconciler
        (``unrecorded_stops``), once it is answered: nothing of the snapshot is in
        flight, so the stale-stop arm retries it on the short grace, with no bound.

        Only a release clears the recorded refusal, with the assignment. A retry
        left unanswered (a timeout or a session end) keeps the row and the refusal
        alike: the snapshot the row is held for is still owed, and a stop while its
        Worker is gone must not mistake the row for one never refused. A later
        refusal rewrites it. It is written only from here, from the late result of a
        final snapshot, from a stop refused over a leftover and, when that write
        failed, from the next stop sent, all under the stop-convergence claim, so the
        value this reads before the dispatch is still the row's when it answers.

        A row whose Worker is not known to hold the store's working set
        (``awaiting_hydrate``: it has not hydrated the server under this assignment, or
        a re-sent start marked it for a new hydrate that has not cleared the mark) is
        not snapshotted at all, and this returns an outcome with nothing set, so the
        caller releases it. That Worker's scratch may be a leftover older than the
        store, and publishing it would replace the newer working set. The next start's
        hydrate displaces the scratch. The row is read here, so all callers pass this
        one check.
        """

        server_id = server.id
        # A dispatched snapshot may outlive its caller, so a finished stop recorded
        # before it no longer means nothing is in flight. A recorded stop refusal goes
        # too: it no longer describes the latest attempt.
        self.unrecorded_stops.forget(server_id)
        self.stop_refusals.forget(server_id)
        async with self.uow:
            current = await self.uow.servers.get_by_id(server_id)
        recorded = None if current is None else current.final_snapshot_refusal
        # The hold this snapshot settles: for a held retry of its late result, and for
        # the count of its session ends.
        hold = None if current is None else current.updated_at
        session_ends = self.final_snapshot_session_ends
        if (
            current is not None
            and current.assigned_worker_id == worker_id
            and current.awaiting_hydrate
        ):
            _LOG.warning(
                "final snapshot skipped for server %s: worker %s is not known to hold "
                "the store's working set, so its scratch may be older than the store. "
                "The store's working set stands, and the next start's hydrate "
                "replaces the scratch (issue #3890)",
                server_id.value,
                worker_id.value,
            )
            session_ends.forget(server_id)
            return _FinalSnapshot()
        # The snapshot budget runs from here, for a failure's wait for the upload.
        began = self.clock.monotonic()
        try:
            snapshot = await self.control_plane.snapshot(
                worker_id=worker_id,
                community_id=server.community_id,
                server_id=server_id,
                final=True,
                hold=hold,
            )
            session_ends.forget(server_id)
            refusal = _FINAL_SNAPSHOT_REFUSALS_KEEPING_THE_WORKER.get(snapshot.status)
            if refusal is not None:
                detail = snapshot.message or snapshot.status.value
                _LOG.warning(
                    "final snapshot for server %s was refused %s by worker %s: %s. "
                    "The worker still holds the working set this snapshot owes, so "
                    "the server stays assigned to it, and the snapshot is retried "
                    "(issue #3697)",
                    server_id.value,
                    snapshot.status.value,
                    worker_id.value,
                    detail,
                )
                # Answered, so nothing of this snapshot is in flight. Recorded as the
                # answer was read.
                self.unrecorded_stops.record(
                    server_id,
                    at=(
                        self.clock.now()
                        if snapshot.answered_at is None
                        else snapshot.answered_at
                    ),
                )
                await self._record_final_snapshot_refusal(
                    server, worker_id, refusal, recorded=recorded
                )
                raise FinalSnapshotRefusedError(detail, status=snapshot.status)
            if not snapshot.success:
                _log_failed_final_snapshot(server_id, snapshot)
                await record_corrupt_working_set(self.uow, server, snapshot)
            return await self._unless_upload_in_flight(
                _FinalSnapshot(
                    answered_at=snapshot.answered_at,
                    published=snapshot.success,
                    failure=_final_snapshot_failure(worker_id, snapshot),
                    torn_worker_id=_torn_by(worker_id, snapshot),
                ),
                server=server,
                worker_id=worker_id,
                began=began,
            )
        except WorkerUnavailableError as exc:
            if exc.upload_may_be_live:
                # TIMEOUT, not disconnect: the Worker may still be uploading. Do NOT
                # claim the snapshot was lost, and signal the caller to HOLD the
                # assignment: an upload finishing within the grace margin still
                # publishes successfully while the row is held.
                _LOG.warning(
                    "final snapshot dispatch TIMED OUT for server %s; the worker may "
                    "still be uploading — holding the "
                    "assignment for the stale-stop arm to clear once grace lapses",
                    server_id.value,
                )
                session_ends.forget(server_id)
                return _FinalSnapshot(upload_may_be_live=True)
            if exc.worker_state is UnavailableWorkerState.NOT_CONNECTED:
                # A Worker that reads connected with no drop instant is back on a
                # new session, which retired this snapshot. The Worker sends nothing
                # more of it, though the data plane may still commit a body of it that
                # it holds (``uploads.py``), and a snapshot that fails waits for that
                # upload (``_unless_upload_in_flight``). A real drop never passes: the
                # teardown fails the snapshot and marks the Worker disconnected with
                # no await between them. The instant is taken before the reads, so any
                # later drop is no earlier than the record, and after the retirement,
                # so the registration's mark is no later than it and leaves it
                # standing.
                at = self.clock.now()
                if (
                    self.control_plane.is_worker_connected(worker_id=worker_id)
                    and self.control_plane.worker_offline_since(worker_id=worker_id)
                    is None
                ):
                    self.unrecorded_stops.record(server_id, at=at)
                _LOG.warning(
                    "final snapshot could not reach the Worker for server %s: its "
                    "session ended. Holding the assignment for the "
                    "disconnected-Worker grace, so a Worker back within it still "
                    "takes the snapshot (issues #3963, #3981)",
                    server_id.value,
                )
                if (
                    session_ends.record(server_id, worker_id=worker_id, hold=hold)
                    >= _SESSION_ENDS_RECORDED_AT
                ):
                    await self._record_held_session_ends(
                        server,
                        worker_id,
                        recorded=None
                        if current is None
                        else current.final_snapshot_failure,
                    )
                raise
            _LOG.error(
                "final snapshot could not reach the Worker for server %s; the "
                "process is gone but the working set was NOT captured "
                "and progression since the last periodic snapshot is lost",
                server_id.value,
            )
        session_ends.forget(server_id)
        return await self._unless_upload_in_flight(
            _FinalSnapshot(
                failure=FinalSnapshotFailure(
                    reason=_FINAL_SNAPSHOT_NOT_SENT, worker_id=worker_id
                )
            ),
            server=server,
            worker_id=worker_id,
            began=began,
        )

    async def _unless_upload_in_flight(
        self,
        snapshot: _FinalSnapshot,
        *,
        server: Server,
        worker_id: WorkerId,
        began: float,
    ) -> _FinalSnapshot:
        """``snapshot``, or a hold while the data plane commits its upload.

        A failed final snapshot does not mean its upload has ended. The Worker's
        command can end at its deadline, or its connection to the data plane can
        be cut, while the API holds the whole body and goes on committing it.
        Released then, the server is open to an at-rest edit or a restore, which
        advances the store, and the commit then loses to it (``stale_generation``)
        with the world since the last periodic snapshot. So a failure first waits
        for the server's uploads from ``worker_id`` that the data plane still has
        in flight, out of what the dispatch left of the snapshot budget, measured
        from ``began`` on the monotonic clock. An upload still in flight after that
        holds the server, as a timeout does (``upload_may_be_live``), and the
        stale-stop arm takes the snapshot again once its grace lapses.

        The wait runs outside any unit of work and holds nothing the commit
        needs. A snapshot that published, or that found no working set, does
        not wait: nothing of it is still committed.
        """

        if snapshot.failure is None:
            return snapshot
        left = self.control_plane.snapshot_timeout_seconds() - (
            self.clock.monotonic() - began
        )
        if await self.store_generation.uploads_settled(
            community_id=server.community_id,
            server_id=server.id,
            worker_id=worker_id,
            timeout=max(left, 0.0),
        ):
            return snapshot
        _LOG.warning(
            "final snapshot for server %s failed while the data plane still "
            "commits an upload of it from worker %s; holding the assignment, so "
            "nothing is written over that upload, for the stale-stop arm to take "
            "the snapshot again once grace lapses (issue #4004)",
            server.id.value,
            worker_id.value,
        )
        return _FinalSnapshot(upload_may_be_live=True)

    async def _record_held_session_ends(
        self,
        server: Server,
        worker_id: WorkerId,
        *,
        recorded: FinalSnapshotFailure | None,
    ) -> None:
        """Record on the held row that its final snapshot keeps meeting a session
        end.

        ``recorded`` is the row's record as read before the dispatch. The same
        record is not written again, so a hold writes it, and publishes its
        frame, once, unless a COMMIT of it went unanswered. A write that fails
        is logged, not raised, as a refusal's is: the session end decides what the
        caller does, and the next one of the hold that records it writes it again.
        The entity takes the record once the row holds it.

        A COMMIT that fails, or whose caller is cancelled at its await, may
        have landed with its answer unread, and then the row holds the record
        with no frame published. That write is noted
        (``final_snapshot_session_ends``), and the next session end that records
        it writes it even when it reads it recorded, which publishes the frame. A
        COMMIT that returns drops the note at once, before the block exits, as
        ``_commit_refusal`` does.
        """

        failure = FinalSnapshotFailure(
            reason=FINAL_SNAPSHOT_SESSION_ENDED, worker_id=worker_id
        )
        session_ends = self.final_snapshot_session_ends
        if recorded != failure or session_ends.unannounced(server.id):
            try:
                async with self.uow:
                    written = await self.uow.servers.record_held_final_snapshot_failure(
                        server.id, failure
                    )
                    try:
                        await self.uow.commit()
                    except BaseException:
                        # A cancellation at the await may leave it landed too.
                        session_ends.record_unannounced(server.id)
                        raise
                    session_ends.announced(server.id)
            except Exception:
                _LOG.warning(
                    "could not record on server %s that its final snapshot keeps "
                    "meeting the end of worker %s's session: the next session end "
                    "records it, or announces it if this write's COMMIT landed "
                    "unanswered (issues #4007, #4507)",
                    server.id.value,
                    worker_id.value,
                    exc_info=True,
                )
                return
            if not written:
                return
        server.final_snapshot_failure = failure

    async def _record_final_snapshot_refusal(
        self,
        server: Server,
        worker_id: WorkerId,
        refusal: FinalSnapshotRefusal,
        *,
        recorded: FinalSnapshotRefusal | None,
    ) -> None:
        """Record on the row that the final snapshot was refused.

        A stop refused over a leftover records the refusal the final snapshot
        would draw for it.

        ``recorded`` is the value the row held before the dispatch; an unchanged
        value is not written again, so a refusal repeated every reconciler tick
        costs no write. The write's guard (still stopped, still this Worker's)
        matches under the stop-convergence claim: every release of a stopped server
        holds the claim, and no start places a row that is still assigned. So the
        entity takes the value whether or not the write changed the row.

        A write that fails is logged, not raised: the refusal it follows decides
        what the caller does, and the database error would otherwise replace it. The
        row is held all the same, since it stays assigned, and keeps ``recorded``
        until the next refused retry writes the refusal. The entity keeps
        ``recorded`` too. The failed write is recorded (``unannounced_refusals``): a
        row awaiting its hydrate takes no final snapshot, so the release of a stale
        assignment holds it on that record as on a refusal the row records, and
        the next stop sent to it writes the refusal before it is sent, whatever
        the Worker answers (``_redispatch_stop``).

        A COMMIT that fails, or whose caller is cancelled at its await, may
        have landed with its answer unread, and then the row holds the refusal
        with no frame published. That write is recorded
        (``unannounced_refusals``), and the next refused attempt writes the refusal
        as a retry even when it reads it recorded, which publishes the frame.
        """

        retry = self.unannounced_refusals.pending(server.id)
        if refusal is not recorded or retry:
            try:
                async with self.uow:
                    await self.uow.servers.set_final_snapshot_refusal(
                        server.id, worker_id, refusal, retry=retry
                    )
                    await self._commit_refusal(server.id)
            except Exception:
                _LOG.warning(
                    "could not record the final-snapshot refusal of server %s: it "
                    "stays assigned to worker %s, and the next refused retry of "
                    "the snapshot records the refusal, or announces it if this "
                    "write's COMMIT landed unanswered (issues #4103, #4152)",
                    server.id.value,
                    worker_id.value,
                    exc_info=True,
                )
                self.unannounced_refusals.record_failed(server.id)
                server.final_snapshot_refusal = recorded
                return
        server.final_snapshot_refusal = refusal

    async def _commit_refusal(self, server_id: ServerId) -> None:
        """Commit the open unit of work, which wrote the refusal.

        A COMMIT that fails, or whose caller is cancelled at its await, may have
        landed with its answer unread, so it is recorded as unannounced. One that
        returns has published the frame, so the record is forgotten at once,
        before the block exits: an exit that raises after it must not leave the
        record behind to repeat the frame.
        """

        try:
            await self.uow.commit()
        except BaseException:
            # A cancellation at the await may leave it landed too.
            self.unannounced_refusals.record(server_id)
            raise
        self.unannounced_refusals.forget(server_id)

    async def redispatch_stop(
        self, *, community_id: CommunityId, server_id: ServerId, force: bool = False
    ) -> Server:
        """``_redispatch_stop`` under the server's stop-convergence exclusion.

        Raises ``LifecycleTransitionConflictError`` without dispatching when another
        stop convergence for the server is in flight.
        """

        with self.stop_convergence.claim(server_id):
            return await self._redispatch_stop(
                community_id=community_id, server_id=server_id, force=force
            )

    async def _redispatch_stop(
        self, *, community_id: CommunityId, server_id: ServerId, force: bool
    ) -> Server:
        """Re-send the stop command to an assigned, desired-stopped server.

        The stop intent committed (``desired_state=stopped``) and a Worker is still
        assigned, but the stop was never delivered or did not end the process. The
        intent stands; only the dispatch is replayed. The placement-load decrement is
        **not** repeated here: the original stop either already decremented it, or the
        in-memory count was lost to a crash and is rebuilt from the authoritative tally
        on reconnect. A failed dispatch raises so the caller retries on a later tick.

        An operator stop of the same row runs this too, without the reconciler's
        grace wait; ``force`` is that caller's, the reconciler's replay is always
        graceful.

        On a CONFIRMED stop (success, or SERVER_NOT_FOUND meaning no live instance
        remains) the final snapshot is taken and THEN the assignment is cleared. A
        failed dispatch keeps the assignment for a same-Worker retry.

        It withdraws the intent again, with a bump, before it sends. The write that
        stopped the row may not have bumped yet (a drain whose commit has not
        returned), or may have bumped before its flip was readable (a commit cancelled
        at its await). A start that compares after this bump is not sent, and one that
        compared before it is queued ahead of this stop, which then stops it for real.
        Without it, a newer start could read the count a failed start read, and that
        start's revert could undo it.

        A row awaiting its hydrate whose write of the stop's ``UNAVAILABLE``
        refusal may not have landed (``unannounced_refusals``), and that records none,
        gets that refusal written before the stop is sent, whatever the Worker then
        answers. The row is then held by the refusal it records, which the server read
        and the status frame carry, so the WebUI offers the release without the
        snapshot that the API accepts for it. A write that fails again leaves the row
        held by the record, and the stop is sent all the same.
        """

        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            if (
                server.desired_state is not DesiredState.STOPPED
                or server.assigned_worker_id is None
            ):
                raise InvalidLifecycleTransitionError(str(server_id.value))
            worker_id = server.assigned_worker_id
            self.stop_intents.bump(server_id)

        if (
            server.awaiting_hydrate
            and server.final_snapshot_refusal is None
            and self.unannounced_refusals.unconfirmed(server_id)
        ):
            # The refusal whose write may not have landed is owed to the row, so the
            # server read offers the release it is held for.
            await self._record_final_snapshot_refusal(
                server, worker_id, FinalSnapshotRefusal.UNAVAILABLE, recorded=None
            )

        self.stop_refusals.forget(server_id)
        self.unrecorded_stops.forget(server_id)
        outcome = await self.control_plane.stop(
            worker_id=worker_id, server_id=server_id, force=force
        )
        if outcome.success or outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # The Worker ran it, behind any start sent before it.
            self.stop_intents.stop_ran(server_id)
        if not outcome.success and outcome.status is not CommandStatus.SERVER_NOT_FOUND:
            # Keep the verdict current across the reconciler's own retries: a replay
            # the Worker refuses again is still settled, so the next tick stays on the
            # short grace and the per-server backoff governs the cadence. Recorded as
            # the answer was read, as ``_stop`` records it.
            self.stop_refusals.record_refusal(
                server_id,
                outcome=outcome,
                at=(
                    self.clock.now()
                    if outcome.answered_at is None
                    else outcome.answered_at
                ),
            )
            if outcome.status is CommandStatus.UNAVAILABLE:
                # A leftover the Worker could not end, recorded as ``_stop`` records
                # it.
                await self._record_final_snapshot_refusal(
                    server,
                    worker_id,
                    FinalSnapshotRefusal.UNAVAILABLE,
                    recorded=server.final_snapshot_refusal,
                )
            raise _dispatch_failure(
                server_id=server_id, kind="StopServer", outcome=outcome
            )
        if outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # No live instance remained on the Worker: the same release the direct stop
            # takes for the same answer.
            await self._release_after_final_snapshot(
                server=server,
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                answered_at=outcome.answered_at,
            )
            return server
        # A confirmed live stop: the same deferred-unassign sequence ``_stop`` takes.
        await self._record_stopped_then_final_snapshot(
            server=server,
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
            answered_at=outcome.answered_at,
        )
        return server

    async def clear_stale_assignment(
        self, *, community_id: CommunityId, server_id: ServerId, worker_connected: bool
    ) -> Server:
        """``_clear_stale_assignment`` under the stop-convergence exclusion.

        ``worker_connected`` is whether the caller found the assigned Worker
        connected when it chose this convergence. Such a Worker that drops before
        Step B's final snapshot is taken, or before the owed stop is sent, keeps
        the row: this raises ``WorkerUnavailableError`` instead of releasing. So does
        the owed stop's own final snapshot, once the Worker has answered the stop,
        when it fails on a session end.

        Raises ``LifecycleTransitionConflictError`` without dispatching or releasing
        when another stop convergence for the server is in flight, and when a
        release without the final snapshot finds an upload of the server from its
        Worker in flight.
        """

        with self.stop_convergence.claim(server_id):
            return await self._clear_stale_assignment(
                community_id=community_id,
                server_id=server_id,
                worker_connected=worker_connected,
            )

    async def _clear_stale_assignment(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_connected: bool,
        force: bool = False,
    ) -> Server:
        """Release a stop wedged at (stopped, stopped|unknown|crashed|stopping,
        assigned).

        The recovery arm for a stop whose deferred unassign never ran: an API crash
        or a cancellation between the observed=stopped commit and the post-snapshot
        clear, an API restart or a Worker disconnect mid-stop (observed=unknown), a
        process that died on its own under a stop intent (crashed), or a stop that
        failed after the Worker emitted stopping. Without it such a row could stay
        assigned: ``StartServer`` 409s on the unassigned-only CAS before flipping
        desired, and the sink does not unassign from a status report.

        For observed=unknown and observed=stopping the reconciler only routes here
        when the Worker is DISCONNECTED; a connected Worker takes the
        redispatch_stop path instead. A live TOCTOU guard verifies the Worker is
        still disconnected at execution time: if it reconnected in between, this
        raises InvalidLifecycleTransitionError so the next tick can redispatch_stop.
        observed=stopping is accepted because the disconnect teardown clears the
        registry entry BEFORE its bulk observed=unknown write
        (``mark_disconnected`` then ``mark_worker_servers_unknown``), so the
        reconciler can legitimately read "disconnected" while the row still reads
        stopping. No final snapshot for either: the process may still be alive, so
        there is no settled working set to capture.

        For observed=stopped or crashed with a CONNECTED Worker, the final snapshot
        is re-driven before clearing the assignment, or a cross-worker re-placement
        would hydrate the stale store generation and roll back. ``observed_state`` is
        deliberately left at crashed: the crash is the truth about how the process
        ended. A Worker DISCONNECTED when the caller chose this convergence and still
        at Step A skips the snapshot, logged loud. Every release made with the Worker
        gone, this one and the unknown and stopping ones, records the missing
        snapshot on the row as ``not_connected``, unless the row awaits its hydrate
        or this process knows that Worker holds nothing for the server as of the
        row's last report (``nothing_held.py``). Every release made without Step B's
        snapshot first reads the data plane's count of the server's uploads from that
        Worker, and while one is still being received or committed it raises
        ``LifecycleTransitionConflictError`` and releases nothing: that upload may
        still publish.

        A snapshot TIMEOUT raises ``WorkerUnavailableError`` so the reconciler backs
        off, and so does a failure whose upload the data plane still commits once the
        wait for it runs out. A snapshot the Worker refuses ``BUSY`` or
        ``UNAVAILABLE`` raises :class:`FinalSnapshotRefusedError` before Step C too,
        keeping the row and its recorded refusal for the next retry. Any other
        snapshot failure, or a working_set_absent refusal, proceeds to clear.

        The clear is guarded like the deferred clear (a still desired=stopped row
        still assigned to that Worker), and also by the ``observed_at`` Step A read:
        a Worker report that landed since, during Step B's snapshot say, leaves the
        row assigned, and the next reconcile acts on that report. No placement-load
        decrement (the stop that wedged the row already decremented).

        A cached ``observed`` of stopped or crashed can also predate a start this
        process sent, which the Worker has not reported on yet. A withdrawal that
        sends no stop leaves exactly that: a drain, or a stop whose commit raised,
        landing after the start compared, or a stop the Worker refused. Releasing
        then would leave the launching instance under an unassigned row. So while a
        start sent here has not been followed by a stop the Worker ran
        (``StopIntentCounter.start_may_be_running``), a connected Worker is sent a
        stop instead, through :meth:`_redispatch_stop` with the caller's ``force``:
        queued behind the start, it is a real stop, and if nothing launched it is
        answered ``SERVER_NOT_FOUND`` and released as here. A disconnected Worker
        discarded every command still queued when its session ended, so its row is
        released, with the exposure the unknown leg already accepts.

        A row awaiting its hydrate (``awaiting_hydrate``) gets no final snapshot in
        Step B, and that snapshot is what would ask the Worker to end a container a
        failed start left. So when the row records a refusal, which a stop the
        Worker refused over such a container records, a connected Worker is sent the
        stop again, the same way, and this releases the row only once the Worker
        confirms that stop. A write of the refusal that failed holds the row the same
        way: this process records it (``unannounced_refusals``) until a later write
        of the refusal is confirmed or the row is released.

        A Worker that drops while this runs keeps the row. When the caller
        (``worker_connected``) or Step A found the Worker connected, it is owed the
        final snapshot or the stop, and a Worker whose session has ended since may
        still hold the working set and reconnect seconds later. So the release raises
        ``WorkerUnavailableError`` (``not_connected``) and leaves the row assigned:
        when the Worker reads disconnected after Step A, and when Step B's snapshot
        fails because its session is gone, at dispatch or in flight, which also
        covers a Worker already back on a new session. The reconciler counts that as
        a failed action, and measures the row's grace from no earlier than the drop.
        Both callers pass the connectivity they read with the row, since a drop
        before Step A's read would otherwise look like a Worker long gone. A Worker
        already gone when the operator's stop began is released at once, once no
        upload of it from that Worker is in flight (above), unless the row records a
        refused final snapshot, or the Worker has not registered with this process
        and a grace has not passed since its listener started: that stop never
        reaches here.

        Step A also withdraws the intent again, with a bump, as
        :meth:`_redispatch_stop` does and for the same reasons. A start that compares
        after the bump is not sent, and one that compared before it is noted as sent,
        which the check above reads in the same step.
        """

        # Step A: validate the triple.
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            worker_id = server.assigned_worker_id
            if (
                server.desired_state is not DesiredState.STOPPED
                or server.observed_state
                not in (
                    ObservedState.STOPPED,
                    ObservedState.UNKNOWN,
                    ObservedState.CRASHED,
                    ObservedState.STOPPING,
                )
                or worker_id is None
            ):
                # The row moved since list_reconcilable snapshotted it; nothing for
                # this recovery arm to do.
                raise InvalidLifecycleTransitionError(str(server_id.value))
            seen_connected = self.control_plane.is_worker_connected(worker_id=worker_id)
            # TOCTOU guard for the unknown and stopping cases: the reconciler routes
            # here only when the Worker is disconnected, but it may have reconnected
            # in between. If so, bail: the next tick will redispatch.
            if server.observed_state in (
                ObservedState.UNKNOWN,
                ObservedState.STOPPING,
            ):
                if seen_connected:
                    raise InvalidLifecycleTransitionError(str(server_id.value))
            # One step, no await: a start compares either before the bump, and is
            # noted as sent here, or after it, and is not sent.
            self.stop_intents.bump(server_id)
            start_may_be_running = self.stop_intents.start_may_be_running(server_id)

        # A Worker the caller or Step A found connected is owed the final snapshot
        # or the stop. If its session has ended since, it may still hold the
        # working set and be back within the disconnected-Worker grace, so the row
        # is kept for that grace, measured from the drop.
        connected = self.control_plane.is_worker_connected(worker_id=worker_id)
        if (worker_connected or seen_connected) and not connected:
            raise WorkerUnavailableError(
                str(worker_id.value), worker_state=UnavailableWorkerState.NOT_CONNECTED
            )

        # A connected Worker here means a stopped or crashed row, or an unknown or
        # stopping one whose Worker reconnected during the unit of work's exit:
        # the next tick would send that one a stop anyway. A row awaiting its
        # hydrate that a refusal holds is sent the stop too: Step B takes no final
        # snapshot of it, so nothing else would ask the Worker about the leftover it
        # refused the stop over.
        if connected and (
            start_may_be_running
            or self.unannounced_refusals.held_awaiting_hydrate(server)
        ):
            return await self._redispatch_stop(
                community_id=community_id, server_id=server_id, force=force
            )

        # Step B: re-drive the final snapshot when the process is gone and the Worker
        # is still reachable.
        snapshot = _FinalSnapshot()
        if (
            server.observed_state in (ObservedState.STOPPED, ObservedState.CRASHED)
            and connected
        ):
            snapshot = await self._final_snapshot(server=server, worker_id=worker_id)
            if snapshot.upload_may_be_live:
                # The connected Worker has not answered the snapshot yet, or the
                # data plane still commits its upload.
                raise WorkerUnavailableError(
                    str(worker_id.value),
                    upload_may_be_live=True,
                    worker_state=UnavailableWorkerState.NO_ANSWER,
                )
        else:
            # No final snapshot is taken here, so none waits for an upload of the
            # server the Worker left in flight. The data plane goes on committing
            # one whose body it holds after the Worker's session has ended
            # (``uploads.py``). Released under it, the server is open to a write
            # the commit then loses to, with the world it was saving. So the row is
            # kept, with the answer a stop convergence already in flight gets, and
            # the next stop or tick releases it once the upload has settled.
            if not await self.store_generation.uploads_settled(
                community_id=community_id,
                server_id=server_id,
                worker_id=worker_id,
                timeout=0,
            ):
                raise LifecycleTransitionConflictError(str(server_id.value))
            if not server.awaiting_hydrate and not self.nothing_held.holds_nothing(
                server_id, worker_id=worker_id, observed_at=server.observed_at
            ):
                # The Worker is gone, so the release below is made without the
                # stop's final snapshot. A row awaiting its hydrate is owed none
                # (``_final_snapshot``). Nor is one whose Worker holds nothing for
                # it since the report the row carries: the store already has
                # everything that Worker had.
                snapshot = _FinalSnapshot(
                    failure=FinalSnapshotFailure(
                        reason=_FINAL_SNAPSHOT_NOT_CONNECTED, worker_id=worker_id
                    )
                )

        # Step C: clear the assignment.
        # The state the row was wedged at, read before Step C rewrites it: the
        # stopping leg below converges observed, and the log branches key off the
        # wedge that was recovered.
        wedged_at = server.observed_state
        if wedged_at is ObservedState.STOPPING:
            # Converge observed to unknown IN THE SAME WRITE as the release. Clearing
            # the assignment alone would leave (stopped, stopping, unassigned): not
            # is_at_rest(), so file, backup, restore and delete keep 409ing
            # "unsettled"; matching no list_reconcilable arm, since every
            # stopped-intent arm requires an assignment; and not healed by an API
            # restart either, because reset_unverifiable_observed_states only
            # rewrites ASSIGNED rows. unknown is what the disconnect's bulk
            # mark_worker_servers_unknown would have recorded, and the TOCTOU guard
            # above has just established the Worker really is disconnected.
            unknown_at = self.clock.now()
            async with self.uow:
                cleared = await self.uow.servers.clear_stale_assignment(
                    server_id,
                    worker_id,
                    # The guard the clear below carries: a report from a Worker
                    # back since Step A matches no row, nor does a row that moved
                    # on otherwise, so it is left untouched.
                    observed_at=server.observed_at,
                    observe_unknown_at=unknown_at,
                )
                if cleared:
                    await _record_final_snapshot(self.uow, server, worker_id, snapshot)
                await self.uow.commit()
            # Mutate the entity only when the guarded write landed.
            if cleared:
                server.observe(ObservedState.UNKNOWN, unknown_at)
        else:
            # Record a failed release of a stopped or crashed row: the process is
            # gone, and no final snapshot can still be uploading. Step B's own
            # snapshot settled (a timeout raised above), the claim is granted only
            # while no other final snapshot is outstanding, and a release without
            # Step B's snapshot found no upload of the server from the Worker in
            # flight. The stopping leg above and the unknown leg here record
            # nothing: their stop was interrupted, not finished, and the Worker may
            # still be driving it. A release after Step B's snapshot is recorded as
            # its answer was read; one with no snapshot answered, as its write
            # begins.
            with (
                self._recording_unwritten_stop(
                    server_id, answered_at=snapshot.answered_at
                )
                if wedged_at is not ObservedState.UNKNOWN
                else nullcontext()
            ):
                async with self.uow:
                    cleared = await self.uow.servers.clear_stale_assignment(
                        server_id, worker_id, observed_at=server.observed_at
                    )
                    if cleared:
                        await _record_final_snapshot(
                            self.uow, server, worker_id, snapshot
                        )
                    await self.uow.commit()
        if cleared:
            _reflect_release(server, snapshot)
            self.unannounced_refusals.forget(server_id)
            if wedged_at is ObservedState.UNKNOWN:
                _LOG.warning(
                    "recovered a stop wedged at (stopped, unknown, assigned) for "
                    "server %s: released worker %s (issue #1599). The worker was "
                    "disconnected; the stop was interrupted mid-flight",
                    server_id.value,
                    worker_id.value,
                )
            elif wedged_at is ObservedState.STOPPING:
                _LOG.warning(
                    "recovered a stop wedged at (stopped, stopping, assigned) for "
                    "server %s: released worker %s and converged observed to "
                    "unknown (issue #2452). The worker was disconnected; the stop's "
                    "dispatch failed after it emitted stopping, and no terminal "
                    "report was ever going to follow",
                    server_id.value,
                    worker_id.value,
                )
            elif wedged_at is ObservedState.CRASHED:
                # Split on whether the final snapshot actually ran: the recovery is the
                # same either way, but whether the crash-window world survived is not.
                if self.control_plane.is_worker_connected(worker_id=worker_id):
                    _LOG.warning(
                        "recovered a stop wedged at (stopped, crashed, assigned) for "
                        "server %s: re-drove the final snapshot and released worker "
                        "%s (issue #2439). The process died on its own under a stop "
                        "intent; without this the row was at rest yet permanently "
                        "unstartable",
                        server_id.value,
                        worker_id.value,
                    )
                elif snapshot.failure is None:
                    # Step B recorded nothing: the Worker holds nothing the store
                    # lacks, so the release loses nothing.
                    _LOG.info(
                        "recovered a stop wedged at (stopped, crashed, assigned) for "
                        "server %s: released worker %s (issue #2439). The worker was "
                        "disconnected, but it holds no working set the store lacks "
                        "(issues #3890, #4312), so nothing was lost",
                        server_id.value,
                        worker_id.value,
                    )
                else:
                    _LOG.warning(
                        "recovered a stop wedged at (stopped, crashed, assigned) for "
                        "server %s: released worker %s (issue #2439). The process "
                        "died on its own under a stop intent; without this the row "
                        "was at rest yet permanently unstartable. The worker was "
                        "disconnected so the final snapshot was not re-driven; the "
                        "crash-window working set survives only in that worker's "
                        "retained scratch, so a cross-worker re-placement loses "
                        "everything since the last periodic snapshot (#845/#847); a "
                        "same-worker start reuses it (#767)",
                        server_id.value,
                        worker_id.value,
                    )
            elif self.control_plane.is_worker_connected(worker_id=worker_id):
                _LOG.info(
                    "recovered a stop wedged at (stopped, stopped, assigned) for "
                    "server %s: re-drove the final snapshot and released worker %s "
                    "(issue #1004)",
                    server_id.value,
                    worker_id.value,
                )
            else:
                _LOG.warning(
                    "recovered a stop wedged at (stopped, stopped, assigned) for "
                    "server %s: released worker %s. The worker was disconnected so "
                    "the final snapshot was not re-driven; a cross-worker "
                    "re-placement loses progression since the last periodic "
                    "snapshot (#845/#847); a same-worker start reuses the retained "
                    "scratch (#767)",
                    server_id.value,
                    worker_id.value,
                )
            # Close the Bedrock tunnel with the release. A row released from a Worker
            # cut off while the server ran reads unknown: no report of the process
            # gone closed the tunnel, so its token would outlive the release.
            await self.bedrock_tunnel_sync.sync_observed(
                server_id=server_id,
                worker_id=worker_id,
                bedrock_port=server.bedrock_port,
                running=False,
            )
        return server

    async def clear_assignment_after_late_snapshot(
        self,
        *,
        server_id: ServerId,
        worker_id: WorkerId,
        outcome: CommandOutcome,
        retry: bool = False,
        hold: dt.datetime | None = None,
    ) -> None:
        """``_clear_assignment_after_late_snapshot``, unless anything is in flight.

        The late result is of a snapshot whose flow has already given up its
        claim, and the control plane no longer counts the snapshot as outstanding when
        this runs. If the server is still in flight (another flow's claim, a
        shielded release, or another outstanding final snapshot), then some other
        upload over the same scratch may be unsettled, and only its own settling
        (or a later reconciler tick) may release the assignment. This result is then
        logged and dropped, not waited on, since it arrives on the Worker's inbound
        stream. Otherwise the release runs under a claim, so no flow starts mid-way.
        """

        if self.stop_convergence.in_flight(server_id):
            _LOG.info(
                "late final-snapshot result for server %s from worker %s left "
                "unapplied: another stop convergence or final snapshot for the "
                "server is still in flight, and it decides the release (issue #3491)",
                server_id.value,
                worker_id.value,
            )
            return
        with self.stop_convergence.claim(server_id):
            await self._clear_assignment_after_late_snapshot(
                server_id=server_id,
                worker_id=worker_id,
                outcome=outcome,
                retry=retry,
                hold=hold,
            )

    async def _clear_assignment_after_late_snapshot(
        self,
        *,
        server_id: ServerId,
        worker_id: WorkerId,
        outcome: CommandOutcome,
        retry: bool,
        hold: dt.datetime | None,
    ) -> None:
        """Release a held assignment on a late final-snapshot result.

        The timeout and cancellation paths of ``_record_stopped_then_final_snapshot``
        and ``_release_after_final_snapshot`` HOLD the row for the stale-stop arm to
        clear once grace lapses, because the Worker may still be uploading. When the
        Worker instead reports the snapshot's outcome LATE, a failure or a SUCCESS
        whose response was slow, the upload is settled and there is no reason to wait
        out grace.

        A late failure does not prove that, though: the Worker's deadline can end
        its command while the data plane still commits the upload. While the data
        plane still has an upload of the server from ``worker_id`` in flight, a
        failure releases nothing and records nothing. This runs on the Worker's
        inbound stream, so it does not wait for that upload: the row stays held for
        the stale-stop arm, whose final snapshot waits for it.

        The held row reads ``(stopped, stopped, assigned)`` OR
        ``(stopped, crashed, assigned)``: the release of a crashed server holds on the
        same snapshot timeout, and deliberately leaves ``observed=crashed`` standing.

        Reuses the same guarded clear as the deferred unassign
        (``clear_assignment_after_final_snapshot``): it matches only a still
        desired=stopped row still assigned to ``worker_id`` (it ignores ``observed``,
        so it releases either shape unchanged). Passing the REPORTING Worker enforces
        the ownership guard at the UPDATE: a forged late result from a non-owning
        Worker matches no row, and a row a racing start re-placed is likewise left
        untouched. The load is by id only: the control-plane seam carries no community
        scope, and the server id is authoritative.

        On a FAILURE publication of the final snapshot is unconfirmed, so a later
        cross-worker re-placement may lose progression since the last periodic
        snapshot. It is logged as on time (``_log_failed_final_snapshot``), and
        recorded on the row as on time. The outcome's ``message``, the Worker's own
        account of the failure, is logged verbatim beside the release.

        ``retry`` marks the servicer's retry of a result whose earlier attempt
        failed. That attempt may have committed the release with its answer lost, so
        a retry also takes a row it finds already unassigned, under the same stopped
        intent, as released, and announces and logs the release that attempt could
        not. It records nothing, and announces the final-snapshot record the row
        holds. That log line says the server was found already released, since
        another flow may have made the release.

        ``hold`` is the hold the snapshot was dispatched to settle: the row's
        ``updated_at`` as ``_final_snapshot`` read it. Between a failed attempt and its
        retry, the result's record no longer counts as outstanding, so a start can
        place the server on the same Worker again and a stop or a drain hold it
        there. A retry that finds the row still held by ``worker_id`` under another
        stamp leaves it, release and refusal alike: that hold waits on its own
        snapshot. A first attempt is not checked: until the result arrives, its
        record counts as outstanding, which keeps every release from the row, and no
        start places a row still assigned. An edit committed between the attempts
        also moves the stamp, and leaves a row this result still holds to the
        stale-stop arm.

        A late refusal that keeps the Worker (``BUSY`` or ``UNAVAILABLE``) releases
        nothing: the row is held exactly as on a refusal answered in time, records
        the refusal, and the refusal is recorded for the reconciler, whose stale-stop
        arm retries the snapshot on the short grace. Every writer of the recorded
        refusal runs under the stop-convergence claim, so a late refusal never marks a
        newer hold: while another final snapshot of the server is outstanding the
        result is dropped above, and a newer one's answer arrives on the same Worker
        stream behind this result, or not at all once that stream ends. A retry of a
        late refusal takes no unassigned row: it has no release to announce, and the
        row it held was released since. On a row it still holds, it announces the
        refusal even when it finds it recorded, by its earlier attempt or before. So
        does a first attempt that follows a write of the refusal, in time or late,
        whose COMMIT failed, which may have landed unannounced.
        """

        refusal = _FINAL_SNAPSHOT_REFUSALS_KEEPING_THE_WORKER.get(outcome.status)
        # The instant the API read the late result, which each held retry of it
        # carries too.
        answered_at = (
            self.clock.now() if outcome.answered_at is None else outcome.answered_at
        )
        # The late result says the upload settled. If the write fails, record it for
        # the reconciler: only an outage's failure is retried, and only while the
        # Worker's session lasts.
        with self._recording_unwritten_stop(server_id, answered_at=answered_at):
            async with self.uow:
                server = await self.uow.servers.get_by_id(server_id)
                if (
                    server is None
                    or server.desired_state is not DesiredState.STOPPED
                    or server.observed_state
                    not in (ObservedState.STOPPED, ObservedState.CRASHED)
                    or (
                        server.assigned_worker_id != worker_id
                        # A retry's earlier attempt may have released the row, its
                        # commit landing unanswered. A refusal makes no release, so a
                        # row released since holds nothing for it.
                        and not (
                            retry
                            and refusal is None
                            and server.assigned_worker_id is None
                        )
                    )
                ):
                    # The row moved since the snapshot was dispatched (a racing start
                    # re-placed it, or it is no longer a held triple): nothing to do.
                    return
                if (
                    retry
                    and server.assigned_worker_id == worker_id
                    and server.updated_at != hold
                ):
                    # The row changed since the snapshot was dispatched, canonically
                    # placed on this Worker again and stopped since the earlier
                    # attempt: a newer hold, which waits on its own snapshot.
                    _LOG.info(
                        "held retry of a late final-snapshot result for server %s "
                        "from worker %s left unapplied: the server changed since "
                        "the snapshot was dispatched (placed on the worker again "
                        "and stopped, or edited), so its own convergence decides "
                        "the release (issue #4081)",
                        server_id.value,
                        worker_id.value,
                    )
                    return
                if (
                    refusal is None
                    and server.assigned_worker_id == worker_id
                    and _final_snapshot_failure(worker_id, outcome) is not None
                    and not await self.store_generation.uploads_settled(
                        community_id=server.community_id,
                        server_id=server_id,
                        worker_id=worker_id,
                        timeout=0,
                    )
                ):
                    # The data plane still commits the snapshot's upload. Released
                    # now, the server is open to a write that the commit then loses
                    # to. This runs on the Worker's inbound stream, so it does not
                    # wait: the row stays held, with nothing recorded, for the
                    # stale-stop arm.
                    _LOG.info(
                        "late failed final snapshot for server %s from worker %s "
                        "left unapplied: the data plane still commits an upload of "
                        "the server from that worker, so the server stays assigned "
                        "to it for the stale-stop arm to take the snapshot again "
                        "once grace lapses (issue #4004)",
                        server_id.value,
                        worker_id.value,
                    )
                    return
                # Only a retry gets here with the row unassigned. It did not make
                # the release it logs: its earlier attempt or another flow did.
                found_released = (
                    " (held retry: found the server already released, by an "
                    "earlier attempt of this result or by another flow)"
                    if server.assigned_worker_id is None
                    else ""
                )
                if refusal is not None:
                    # A write of the refusal, in time or late, whose COMMIT
                    # failed may have landed unannounced.
                    await self.uow.servers.set_final_snapshot_refusal(
                        server_id,
                        worker_id,
                        refusal,
                        retry=retry or self.unannounced_refusals.pending(server_id),
                    )
                    await self._commit_refusal(server_id)
                    cleared = False
                else:
                    cleared = (
                        await self.uow.servers.clear_assignment_after_final_snapshot(
                            server_id, worker_id, retry=retry
                        )
                    )
                    # A row found released holds what its release recorded,
                    # which may not have been announced either.
                    if cleared and found_released:
                        await self.uow.servers.announce_final_snapshot_failure(
                            server_id
                        )
                    elif cleared:
                        await _record_final_snapshot(
                            self.uow,
                            server,
                            worker_id,
                            _FinalSnapshot(
                                published=outcome.success,
                                failure=_final_snapshot_failure(worker_id, outcome),
                                torn_worker_id=_torn_by(worker_id, outcome),
                            ),
                        )
                    await self.uow.commit()
        if refusal is not None:
            # Answered, so nothing of the snapshot is in flight.
            self.unrecorded_stops.record(server_id, at=answered_at)
            _LOG.warning(
                "LATE final snapshot for server %s was refused %s by worker %s: %s. "
                "The worker still holds the working set this snapshot owes, so the "
                "server stays assigned to it, and the snapshot is retried "
                "(issue #3697)",
                server_id.value,
                outcome.status.value,
                worker_id.value,
                outcome.message or outcome.status.value,
            )
            return
        if not cleared:
            return
        self.unannounced_refusals.forget(server_id)
        # Close the Bedrock tunnel with the release, as every release does.
        await self.bedrock_tunnel_sync.sync_observed(
            server_id=server_id,
            worker_id=worker_id,
            bedrock_port=server.bedrock_port,
            running=False,
        )
        if outcome.success:
            # The publish removed the Worker's scratch, so the held entry from before
            # it names a tree that is gone. Not on a row found released: the server
            # may have been placed on this Worker again since the earlier attempt,
            # whose entry this would drop.
            if not found_released:
                self.control_plane.forget_held_generation(
                    worker_id=worker_id, server_id=server_id
                )
            _LOG.info(
                "released worker %s for server %s on a LATE successful final "
                "snapshot: the publish landed but its result arrived after the "
                "dispatch was abandoned (timed out or cancelled), so the held "
                "assignment is cleared now instead of waiting out the stale-stop "
                "arm (#891/#901)%s",
                worker_id.value,
                server_id.value,
                found_released,
            )
        else:
            _log_failed_final_snapshot(
                server_id,
                outcome,
                late_release=(
                    f". Its result arrived LATE: released worker {worker_id.value} "
                    "now instead of waiting out the stale-stop arm "
                    f"(#891){found_released}"
                ),
            )


@dataclass(frozen=True)
class StopServersAssignedToWorker:
    """Mark every server a drained Worker holds ``desired=stopped`` (FR-WRK-5).

    The stop half of draining a Worker: the per-server compare-and-set of
    :func:`_mark_stopped`, applied to the set of servers a Worker holds. The fleet
    context reaches it through its own ``AssignedServerStopper`` Port, bound to this
    use case at the adapter layer.

    Returns the ids whose compare-and-set APPLIED, in the order they were flipped:
    a server a concurrent stop already moved out of running, or one that moved off
    this Worker since it was listed, is skipped (not an error) and NOT reported. This
    call drops the placement load of each flip itself, as its commit returns. The
    assignment is left intact: this use case only records the intent, and the
    reconciler's ``redispatch_stop`` drives the actual graceful stop, its final
    snapshot and the release (see the ``SetWorkerDrain`` module docstring for the
    convergence model).
    """

    uow: UnitOfWork
    clock: Clock
    control_plane: ControlPlane
    # Bumped for every server this drain withdraws from running
    # (``stop_intents.py``); the one process-wide instance in production.
    stop_intents: StopIntentCounter = field(default_factory=StopIntentCounter)
    # Held for each listed server from before its compare-and-set through the
    # commit, the bumps and the load decrements (``start_intent_lock.py``).
    # Process-wide in production, shared with every StartServer; the private default
    # only serves the call sites (unit tests) that never race a start.
    start_intent_lock: StartIntentLock = field(default_factory=StartIntentLock)

    async def __call__(self, *, worker_id: WorkerId) -> list[ServerId]:
        stopped: list[Server] = []
        async with self.uow:
            assigned = [
                server
                for server in await self.uow.servers.list_desired_running_assigned()
                if server.assigned_worker_id == worker_id
            ]
            # In id order: each flip holds its row lock until the commit, and every
            # bulk write of server rows locks them in that order too (the
            # repository's ``mark_worker_servers_unknown`` and
            # ``_write_observed_state``), so a drain cannot deadlock with a
            # disconnect of its Worker. The listing has no order.
            ordered = sorted(assigned, key=lambda server: server.id.value)
            async with AsyncExitStack() as held:
                # Every lock before any write, so the drain holds no row lock while
                # it waits for one: the start or revert holding it writes that
                # server's row.
                for server in ordered:
                    await held.enter_async_context(
                        self.start_intent_lock.hold(server.id)
                    )
                for server in ordered:
                    if await _mark_stopped(self.uow, server, at=self.clock.now()):
                        stopped.append(server)
                # Withdrawn, as in ``StopServer``, and also when the commit raises,
                # since it may have landed (``stop_intents.py``). Each bump records
                # the stamp its flip wrote, as a stop's does.
                try:
                    await self.uow.commit()
                finally:
                    for server in stopped:
                        self.stop_intents.bump(server.id, flipped_at=server.updated_at)
                # Each flip's load drops as the commit returns, before the unit of
                # work's exit, as in ``StopServer``, and not on a commit that raises.
                # Still under the locks: a newer start of one of these servers reads
                # its count after the bump above and confirms its load after this, so
                # neither lands on its intent.
                for server in stopped:
                    self.control_plane.decrement_assignment(
                        worker_id=worker_id, server_id=server.id
                    )
        return [server.id for server in stopped]


@dataclass(frozen=True)
class RestartServer:
    """Restart a running server in place (server:restart, FR-SRV-2).

    Nothing to compensate on a failed dispatch: restart commits no desired-state
    change (the compare-and-set below only asserts the row is still running on the
    Worker it read), and ``desired_state=running`` remains the correct intent
    whatever the Worker did, including the case where it stopped the server and
    failed to relaunch it. The reconciler converges that from the same row.

    The player-group files the server is owed ride the restart. The Worker writes
    them into its own working set once the stop has confirmed and before the
    relaunch, so nothing is written to the store and nothing is hydrated. Only when
    the restart succeeds do their marks clear and the files become unpublished, owed
    until a snapshot of that working set publishes. A write that fails fails the
    restart with
    the Worker's file refusal, and the server is left stopped, as after any failed
    relaunch; the reconciler's ``redispatch_start`` then carries the same files on
    its start.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    clock: Clock
    # The store's generation once a restart succeeded, for the files it wrote.
    store_generation: StoreGenerationReader
    # The RCON password of the server.properties seed each restart carries.
    token_generator: Callable[[], str] = field(default=new_rcon_password)
    # The ``server.public_base_url`` the seed's resource-pack URL is built on.
    public_base_url: str = ""

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            if (
                server.desired_state is not DesiredState.RUNNING
                or server.assigned_worker_id is None
            ):
                raise InvalidLifecycleTransitionError(str(server_id.value))
            worker_id = server.assigned_worker_id
            # The compare-and-set asserts the row is still running before we
            # dispatch, so a stop that won a concurrent race turns this into a
            # transition conflict rather than a restart of a server already moving to
            # stopped (FR-SRV-2). It asserts the Worker too: a failed placement's
            # undo, or a placement elsewhere after it, turns this into the same
            # conflict, rather than writing this read's Worker back onto the row and
            # restarting a server that Worker does not run.
            server.updated_at = self.clock.now()
            applied = await self.uow.servers.update_lifecycle(
                server,
                expected_from=DesiredState.RUNNING,
                expected_assigned_worker_id=worker_id,
            )
            if not applied:
                raise LifecycleTransitionConflictError(str(server_id.value))
            owed = await render_pending_group_files(self.uow, server_id)
            # The server's pack, for the seed below.
            pack = await read_assigned_resource_pack(
                self.uow, server_id=server_id, public_base_url=self.public_base_url
            )
            await self.uow.commit()

        # A fresh seed, as a start's (``StartServer._launch``), so the restart
        # rotates the RCON password and writes the pack keys of the current
        # assignment too. The Worker applies it instead of the one its start
        # carried. A row with no assigned port has nothing to seed, and the
        # relaunch applies the start's.
        seed = (
            start_properties_seed(
                game_port=server.game_port,
                rcon_password=self.token_generator(),
                resource_pack=pack,
            )
            if server.game_port is not None
            else b""
        )
        # The relaunch is not noted as a sent start. In-process, the entry the
        # server's own start left covers it; after an API restart it is not covered.
        outcome = await self.control_plane.restart(
            worker_id=worker_id,
            server_id=server_id,
            edits=owed.carried(worker_id, hydrates=False),
            server_properties_seed=seed,
        )
        if is_working_set_absent_refusal(outcome):
            # The Worker refused the RELAUNCH because the id's working set is not on
            # its disk. This arm must precede the generic SERVER_NOT_FOUND one below,
            # which would otherwise call this "not running", a statement about a
            # server THIS restart just stopped.
            #
            # The refusal is emitted after the stop confirmed, so there is nothing to
            # re-dispatch from here. The row keeps desired=running and its assignment,
            # so the reconciler calls ``redispatch_start``; if that start skips its
            # hydrate it meets the SAME guard, and ``_launch`` replays it WITH the
            # full hydrate.
            #
            # Log it: a live Worker's scratch was destroyed out of band.
            _LOG.warning(
                "worker %s refused the restart of server %s on its relaunch: it "
                "holds no working set for this id. The scratch was destroyed out of "
                "band under a running Worker; the server is left down and the "
                "reconciler re-launches it WITH a full hydrate (%s)",
                worker_id.value,
                server_id.value,
                outcome.message,
            )
            raise _dispatch_failure(
                server_id=server_id,
                kind="RestartServer",
                outcome=outcome,
                reason=_WORKING_SET_ABSENT_REASON,
            )
        if outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # The Worker holds no live instance for this id, so there is nothing to
            # restart: the id was never started on this Worker, or the process
            # crashed. An in-flight command is BUSY instead, and a recorded
            # failed-stop orphan, which may still be alive, INVALID_STATE (next arm).
            # Surface it as not-running, as SendServerCommand does.
            raise ServerNotRunningError(str(server_id.value))
        if outcome.status is CommandStatus.INVALID_STATE:
            # The Worker holds a failed-stop orphan for this id: an instance whose
            # driver Stop could not confirm termination, so its process is probably
            # still alive, holding its port and writing its world. It is the only
            # INVALID_STATE of a restart, so the reason is unambiguous.
            #
            # It must NOT be reported as not-running (the operator would read a
            # live server as down). Naming it lets the client say the honest thing:
            # stop the server again to retry the termination.
            raise _dispatch_failure(
                server_id=server_id,
                kind="RestartServer",
                outcome=outcome,
                reason=FAILED_STOP_ORPHAN_REASON,
            )
        if not outcome.success:
            # The relaunch refused over a torn set leaves the server down, as every
            # relaunch refusal does, and held.
            await _hold_torn_working_set(self.uow, server_id, worker_id, outcome)
            raise _dispatch_failure(
                server_id=server_id, kind="RestartServer", outcome=outcome
            )
        await _record_written_on_worker(
            self.uow, self.store_generation, community_id, server_id, worker_id, owed
        )
        return server


@dataclass(frozen=True)
class SendServerCommand:
    """Forward an RCON/console command to a running server (FR-SRV-5).

    Permission ``server:command``.
    """

    uow: UnitOfWork
    control_plane: ControlPlane

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, line: str
    ) -> str:
        size = console_line_bytes(line)
        if size > MAX_CONSOLE_LINE_BYTES:
            # The HTTP schemas refuse such a line when it is written, so this is a
            # stored line from before that bound existed: a schedule's command or
            # warning message. Nothing is sent: the game server would drop the RCON
            # connection on it without answering.
            raise CommandDispatchError(
                f"console line is {size} bytes, over the "
                f"{MAX_CONSOLE_LINE_BYTES}-byte limit",
                reason="console_line_too_long",
            )
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            if (
                server.observed_state is not ObservedState.RUNNING
                or server.assigned_worker_id is None
            ):
                raise ServerNotRunningError(str(server_id.value))
            worker_id = server.assigned_worker_id

        outcome = await self.control_plane.command(
            worker_id=worker_id, server_id=server_id, line=line
        )
        if outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # The server stopped between the observed-running check above and this
            # dispatch: the Worker holds no instance for it. Surface it as
            # not-running.
            raise ServerNotRunningError(str(server_id.value))
        if outcome.status is CommandStatus.INVALID_STATE:
            # The Worker holds a failed-stop orphan instead: the process is probably
            # still alive, so the console must not answer "not running" about it. It
            # is the only INVALID_STATE of a console command.
            raise _dispatch_failure(
                server_id=server_id,
                kind="ServerCommand",
                outcome=outcome,
                reason=FAILED_STOP_ORPHAN_REASON,
            )
        if not outcome.success:
            raise _dispatch_failure(
                server_id=server_id, kind="ServerCommand", outcome=outcome
            )
        return outcome.output
