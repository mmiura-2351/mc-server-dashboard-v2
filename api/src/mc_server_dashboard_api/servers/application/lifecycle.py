"""Server lifecycle use cases: start, stop, restart, RCON (Section 6.5, FR-SRV-2/5).

These run after the route's authorization dependency has admitted the caller, so
they assume an authorized member and only do the lifecycle work. They coordinate
the authoritative ``server`` record (desired state + assigned Worker) with the
fleet through the :class:`ControlPlane` seam (placement, command dispatch,
placement-load tracking).

Consistency model — *dispatch after commit; compensate on a failed start only*.
The DB write (desired state, assignment) and the control-plane dispatch cannot be
one atomic unit: the dispatch crosses a network to a separate process. We commit
the intent first, then dispatch. The alternative — dispatch inside the
transaction — would hold the transaction open across a network round trip and
still could not roll back a command the Worker already applied. Choosing
commit-first keeps the desired state durable and the failure path explicit
(CONTROL_PLANE.md Section 4.2; the API's desired state is authoritative,
Section 4.4).

Compensation is **start-scoped**, and only ``StartServer`` has ``_compensate`` /
``_unassign``. Where a failed start would otherwise leave ``desired=running`` for
a server that demonstrably did not start, it honestly reverts the committed write
(the classification is spelled out below). ``StopServer`` and ``RestartServer``
deliberately do NOT compensate — the committed intent stays and the reconciler
converges it; each class docstring says why (issue #2435).

Stale-intent window — *honest about the gap, not papered over*. If the process
crashes (or the request is cancelled) between the commit and the dispatch, the
intent is durable but the command was never sent: a ``StartServer`` leaves
``desired_state=running`` with no Worker ever told to start, and a ``StopServer``
leaves ``desired_state=stopped`` with no Worker ever told to stop. This is not
silently corrected here — there is no in-line retry — but it is observable: the
divergence shows up as ``desired_state`` not matching the Worker-reported
``observed_state``. Closing the window (re-dispatching durable-but-unsent intent)
is a reconciler's job, tracked separately; the in-line compensation above covers
every failure where NO instance can be live on the assigned Worker — not only
pre-dispatch ones. That includes the pre-dispatch failures where the start command
demonstrably never reached the Worker (placement, jar provisioning, a failing
skip-hydrate generation read, a failed hydrate, a failed re-read before the send,
or a hydrate the Worker was not connected for) AND a post-dispatch explicit
refusal that definitively did not start (``PORT_CONFLICT``, ``IMAGE_MISSING``,
``DRIVER_UNAVAILABLE``, ``INTERNAL``). Only a timeout/lost-response AFTER the start
was sent (the command MAY have been applied), a post-dispatch ``BUSY`` outcome (the
Worker refusing because another mutating command is already in flight, or because a
failed-stop orphan it is still converging holds the id — either way the outcome is
unknown), a post-dispatch ``UNAVAILABLE`` or ``EXPIRED`` outcome (a container the
driver could not end may run, or the start waited behind a restart of the server,
issue #3923), an ``INVALID_STATE`` outcome of the start or of its hydrate (the Worker
refusing because an instance is already live there), and a hydrate refused ``BUSY``,
``UNAVAILABLE`` or ``EXPIRED`` or left unanswered (an answer that does not rule an
instance there out, or none), do NOT compensate — see the assignment-stickiness
note below.

Start dispatch is hydrate-then-start (FR-DATA-4). After the intent commits,
``StartServer`` first drives the Worker to pull the authoritative working set from
Storage (a server with no published working set and no resolved JAR in the pool
is a 204: the Worker unpacks nothing, leaves the rest of its working dir as it is
and records generation 0), then dispatches the launch; a failure before the
start command is sent (a failed hydrate, unless its refusal or lost answer leaves
an instance on the Worker possible as below, or a hydrate the Worker was not
connected for) compensates the committed intent. The
launch carries a conventional ``server.jar`` relpath and the server's recorded MC
version (FR-EXE-5: the Worker picks the Java runtime).

Assignment stickiness after dispatch (the orphan-placement invariant, issue #101).
ONCE A START COMMAND HAS BEEN SENT FOR A SERVER, THE RECONCILER NEVER PLACES IT ON
A DIFFERENT WORKER until the assignment is cleared by an authoritative path, a
stop's release (a Worker disconnect does not clear it). Both the normal start
(``__call__``) and the reconciler's ``place_and_start`` therefore distinguish
WHERE a launch failed: a
pre-dispatch failure (placement, jar provisioning, a failed hydrate) is safe to
revert, but a post-dispatch timeout/lost-response ``WorkerUnavailableError`` whose
command MAY have been applied KEEPS the assignment and ``desired=running`` so the
next reconcile tick redispatches to the SAME Worker (where an ``INVALID_STATE``
resolves the lost-response case as already-running). An ``INVALID_STATE`` outcome
returned straight to ``__call__`` is the same case observed synchronously: the
instance is DEFINITELY live on the assigned Worker, so it likewise keeps the
assignment and ``desired=running`` and records observed=running rather than
compensating. The Worker's double-start guard is per-process, so reverting a
possibly-started or definitely-running server — and letting a later start place it
elsewhere — would spawn a second live instance (issue #773/#774).

A hydrate the placed Worker refuses ``INVALID_STATE`` is therefore not a failure
before dispatch in the sense above, though no start was sent: it proves an instance
already live on that Worker, one the row did not name, which placement cannot see
(issue #3865). Both ``__call__`` and ``place_and_start`` keep the assignment and
record observed=running. In the same transaction they owe the group-managed player
files again: the start regenerated them into the store, but the instance runs its
own working set, and its snapshots publish that set's files over the store.
``place_and_start`` then returns, as nothing failed; ``__call__`` answers
``InvalidLifecycleTransitionError``, since its start launched nothing and the
instance may run an older working set than the store's. Both write a
``server:adopt_instance`` audit row (issue #4004), since that working set may be
published over a restore or file edit made before the start.

A hydrate refused ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED`` is not a failure before
dispatch in that sense either (issue #3890). It proves no instance, but it does not
rule one out on that Worker (``_HYDRATE_REFUSALS_KEEPING_THE_WORKER``): another
command or a failed-stop orphan holds the id, a container the Worker does not track
may run against the working set, or the hydrate expired before the Worker looked.
Both ``__call__`` and ``place_and_start`` keep the assignment, record
observed=unknown, and raise the refusal as before, so the reconciler retries the
start on that same Worker. A hydrate that got no answer, because it timed out or
the Worker's session ended while it waited, is kept the same way (issue #3923): the
lost answer may have been any of these, or ``INVALID_STATE``.

A kept Worker has not hydrated the server, and its scratch may be a leftover older
than the store. The placement's commit sets the row's ``awaiting_hydrate``, as
does a ``redispatch_start`` that hydrates its Worker (issue #4024), and ``_launch``
clears it only once the Worker holds the store's working set, and only for its own
placement. While it is set, nothing publishes a snapshot from that Worker: the
periodic tick skips the row, ``_final_snapshot`` takes none and lets the stop
release, and the data plane refuses every publish from the Worker. A
``running`` report from the Worker clears it too, since that instance's working set
is what its snapshots capture from then on. A write of ``running`` that clears the
mark, that report's or the convergence of an ``INVALID_STATE`` answer, records the
instance's adoption as a ``server:adopt_instance`` audit row (issue #4728,
``adoption_event``).

"Definitely live" is now the WHOLE meaning of an ``INVALID_STATE`` start outcome,
and that is what makes every convergence site sound. Until issue #2476 the Worker
answered the same code for a pending failed-stop orphan — an instance it could not
confirm dead, which is as likely to be a corpse as a live process — so the
convergence could manufacture ``observed=running`` for a server that was down, with
no StatusChange ever coming to repair it (issue #2467). The Worker now answers
``BUSY`` for that case (its converger is resolving the orphan, so the start will be
accepted on a later tick), which the ``BUSY`` arms below already handle: retry, do
not converge. Nothing else reaches ``INVALID_STATE`` on a start or a hydrate.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import uuid
from collections.abc import Callable, Iterator, Sequence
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
    regenerate_pending_group_files,
    render_pending_group_files,
)
from mc_server_dashboard_api.servers.application.nothing_held import NothingHeld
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
    FileEdit,
    HeldServerWorkerNotConnectedError,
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
    ServerNotFoundError,
    ServerNotRunningError,
    ServerPartlyDeletedError,
    SnapshotUploadInFlightError,
    WorkerNotYetReconnectedError,
    WorkingSetTornError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
from mc_server_dashboard_api.servers.domain.groups import GroupKind, PendingGroupSync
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
    new_server_properties,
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

# The conventional JAR path inside a hydrated working set. The Worker launches
# against this relpath once the working set is hydrated (see __call__).
_DEFAULT_JAR_RELPATH = "server.jar"

# The phrase identifying a Worker refusal whose reason is "I hold no working set
# for this id" inside its SERVER_NOT_FOUND message. The wire result carries only a
# code and a human-readable message, and the code alone must not discriminate: a
# hypothetical OTHER SnapshotTrigger SERVER_NOT_FOUND must keep the loud final-
# snapshot ERROR (issue #1790). The phrase is pinned on the Worker side
# (worker/internal/application/instancemanager/instancemanager.go — handleSnapshot's
# stopped-id refusal, issue #1713, and launchReserved's guard, issue #2499/#2802)
# with a cross-reference to this constant — reword all of them together, which the
# gate now holds rather than a reader's memory: both messages are declared in
# proto/contract/command_error_contract.json ("messages"), the Worker test asserts
# its emissions against them, and this constant is pinned equal to the phrase they
# declare (issue #2843). It is kept verbatim for the emptied-in-place scratch the
# marker predicate also refuses (issue #2802): the prose is a shade imprecise there,
# but the discriminator is exact.
_WORKING_SET_ABSENT_MARKER = "working dir absent"

# The 409 body reason for a RESTART the Worker refused on its relaunch because the
# id's working set is not on its disk (issue #2802). It is not in
# ``_SANITIZED_REASONS`` for the same reason ``FAILED_STOP_ORPHAN_REASON`` is not:
# that map is keyed by status alone, and this refusal is told from a plain
# ``SERVER_NOT_FOUND`` by the message phrase, not by the code. Distinct from
# "not running" on purpose — the server is down because this restart's own stop put
# it down, and what the operator has to act on is the scratch.
_WORKING_SET_ABSENT_REASON = "working_set_absent"

# The hydrate refusals after which an instance of the server may still run on the
# Worker that refused, though the server's record does not name it (issue #3890).
# Placement cannot see such an instance, so a start or placement that gave the
# Worker back would let the next one start the same world on a second host. Each
# is answered before the Worker could rule an instance out, which only an answer
# given after both ``reserve()`` and its leftover check passed does:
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
# held through the transfer, and the rest are not reachable on a hydrate this API
# sends (CONTROL_PLANE.md Section 5).
_HYDRATE_REFUSALS_KEEPING_THE_WORKER = frozenset(
    {CommandStatus.BUSY, CommandStatus.UNAVAILABLE, CommandStatus.EXPIRED}
)

# The hydrate answers that leave the Worker's working set as it was (issue #4024):
# the Worker refused the hydrate before the pull, or never ran it. A failed transfer
# is not one of them by its code: the Worker can report it after its swap renamed the
# new tree in. It says which in the outcome's ``swap_began`` (issue #4041), and only a
# ``False`` there says the swap never began. ``WORKING_SET_TORN`` is refused before
# any transfer (issue #3204).
_HYDRATE_REFUSALS_BEFORE_THE_SWAP = _HYDRATE_REFUSALS_KEEPING_THE_WORKER | {
    CommandStatus.INVALID_STATE,
    CommandStatus.WORKING_SET_TORN,
}

# The final-snapshot refusals that keep the Worker assigned (issue #3697, the
# owner decision on #3701), each with the refusal the row records. The Worker
# answers both before it packs anything, so nothing of that snapshot is in
# flight, and neither says the working set is gone:
#
# * ``BUSY``: another command holds the id's reservation, or a failed-stop orphan
#   the Worker is still converging does. The id frees once that settles.
# * ``UNAVAILABLE``: a container of the server the Worker does not track may be
#   writing the working set (a leftover the final snapshot could not end), or the
#   daemon could not say.
#
# Releasing on either would let the next start place the server on another
# Worker, or an at-rest write advance the store, and the progression the
# snapshot still owes would be lost. Every other answer releases as before: the
# decision keeps the hold to these two, since holding on a failure such as a
# storage outage would refuse a same-Worker start that loses nothing today.
_FINAL_SNAPSHOT_REFUSALS_KEEPING_THE_WORKER = {
    CommandStatus.BUSY: FinalSnapshotRefusal.BUSY,
    CommandStatus.UNAVAILABLE: FinalSnapshotRefusal.UNAVAILABLE,
}

# The two reasons of a ``FinalSnapshotFailure`` that no Worker answered (issue
# #3977); every other one is the ``CommandStatus`` the Worker did.
_FINAL_SNAPSHOT_NOT_SENT = "not_sent"
_FINAL_SNAPSHOT_NOT_CONNECTED = UnavailableWorkerState.NOT_CONNECTED.value

# How many final snapshots in a row of one hold meet a session end before the
# row records it (``FINAL_SNAPSHOT_SESSION_ENDED``, issue #4007). The first is
# usually the operator's stop, so the next two are the reconciler's retries.
_SESSION_ENDS_RECORDED_AT = 3


def is_working_set_absent_refusal(outcome: CommandOutcome) -> bool:
    """Whether an outcome is the Worker's "I hold no working set for this id" refusal.

    True exactly for the two Worker sites that answer SERVER_NOT_FOUND with the
    pinned phrase, both meaning the id's working set is not held at the scratch root
    — and neither of them a bare directory stat any more, so a scratch emptied in
    place says it as loudly as an absent directory (the launch site keys on the
    generation marker since issue #2802, the snapshot site on the working set's
    content since issue #2813):

    * a stopped-id SnapshotTrigger whose scratch the Worker already GC'd after a
      PUBLISHED final snapshot (issue #1713) — a duplicate dispatch whose original
      result was lost, not a data-loss event (issue #1790). Since issue #2813 it
      also covers a scratch that exists but holds nothing to capture (emptied out of
      band, or only the generation marker), refused before the pack instead of after
      the ``400 empty_snapshot`` staging gate;
    * ``launchReserved``'s guard, which serves TWO kinds because every launch goes
      through it (issue #2802). On a StartServer the API sent WITHOUT a preceding
      hydrate it is the launch-time floor under the held-working-set inventory
      (issue #2499). On a RestartServer it is the RELAUNCH, refused once the
      restart's own stop confirmed: the server is left down for the reconciler,
      whose ``redispatch_start`` meets the same guard and takes the #2499 replay,
      so the recovery is stop -> hydrate -> start.

    The readings do not collide: a caller matches it on the outcome of the kind it
    dispatched, and no kind emits the phrase for any other reason.

    Public because the periodic snapshot scheduler reads the same refusal to mean
    "nothing left to capture" (issue #2480); the marker constant stays here, where
    the Worker-side comments cross-reference it.
    """

    return (
        outcome.status is CommandStatus.SERVER_NOT_FOUND
        and _WORKING_SET_ABSENT_MARKER in outcome.message
    )


async def record_corrupt_working_set(
    uow: UnitOfWork, server: Server, outcome: CommandOutcome
) -> None:
    """Record a snapshot the Worker refused over corrupt region files (#900).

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
    """Mark the server when its Worker refused over a set it knows is torn (#3204).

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
    """Whether a start's hydrate reached the Worker and got no answer (#3923).

    It timed out, or the Worker's session ended while it waited. Either way the
    Worker may have answered that an instance of the server runs there, so the
    start keeps it, as for a hydrate refused BUSY (issue #3890). A hydrate the
    Worker was not connected for, or that this API could not send, was never
    sent, and gives the Worker back.
    """

    return isinstance(exc, WorkerUnavailableError) and (
        exc.upload_may_be_live or exc.session_ended_in_flight
    )


def _final_snapshot_failure(
    worker_id: WorkerId, outcome: CommandOutcome
) -> FinalSnapshotFailure | None:
    """What the release records of a final snapshot's answer (issue #3977).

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
    failure and not when its result arrived (issue #2981). The failure is ERROR
    (issue #841): no retry follows for a stopped server. The release then records
    it on the row (``final_snapshot_failure``, issue #3977), with the status only:
    the Worker's own message is in this line alone. The one exception is the
    Worker's working_set_absent refusal (issue #1713), which is INFO (issue #1790)
    and is not recorded. ``late_release`` ends a late result's line with the
    release it made, and is empty in time.
    """

    if is_working_set_absent_refusal(outcome):
        # The Worker holds no working dir for this id, so there is nothing this
        # dispatch could have captured and the ERROR would be a false alarm that
        # trains operators to ignore the line that matters (issue #1790). The
        # Worker keeps no tombstone, so it cannot say WHICH of the benign causes
        # applies, and neither can this line — claiming "a prior final snapshot
        # captured it" overstates two of them. Any OTHER failure, including a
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
    """Mutable marker recording whether a start command was sent (issue #101).

    Threaded into :meth:`StartServer._launch` so the orphan-placement path can read
    the dispatch boundary on both the normal-return and exception paths: once the
    start command MAY have reached the Worker, the assignment must stick (the
    reconciler must never re-place a started server on a different Worker).
    """

    attempted: bool = False
    # Whether the hydrate was sent (issue #4024): until then the Worker's working
    # set is as it was.
    hydrate_sent: bool = False


@dataclass(frozen=True)
class _FinalSnapshot:
    """What became of a stop's final snapshot, for the release that follows it.

    All of it unset is a snapshot that was not owed or found nothing to take (the
    ``awaiting_hydrate`` skip, working_set_absent): the release then leaves a
    recorded failure as it is, but for the record of the hold it ends (issue
    #4007).
    """

    # The dispatch TIMED OUT and the Worker may still be uploading, or it failed
    # while the data plane still commits its upload (issue #4004): the caller
    # holds the assignment (issue #847).
    upload_may_be_live: bool = False
    # The instant the API read the answer (issue #4117), ``None`` with no answer.
    answered_at: dt.datetime | None = None
    # It published: the release clears a recorded failure (issue #3977).
    published: bool = False
    # It failed: the release records this (issue #3977).
    failure: FinalSnapshotFailure | None = None
    # The Worker refused it over a working set torn at rest, and recorded its
    # verdict: the release marks the row with that Worker (issue #3204).
    torn_worker_id: WorkerId | None = None


async def _record_final_snapshot(
    uow: UnitOfWork, server: Server, snapshot: _FinalSnapshot
) -> None:
    """Write what became of the final snapshot, with its release (issue #3977).

    Called in the release's transaction once it landed, so a release that fails
    records nothing: the row stays held, and the reconciler takes the snapshot
    again. ``server`` is the row as read before the snapshot. A release that
    records nothing still clears a record of the hold it ends (issue #4007).
    A snapshot refused over a torn set marks the row (issue #3204).
    """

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
    """The Worker that holds the set torn, if the final snapshot says so (#3204).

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

    The single flip both stop paths share (issue #2578): :class:`StopServer` for one
    server, :class:`StopServersAssignedToWorker` for every server a drained Worker
    holds. Returns whether the compare-and-set applied; ``False`` means a concurrent
    transition already moved the row out of running, or off the Worker it was read
    on (issue #3792), which the two callers answer differently — a single stop
    raises a conflict, a drain skips that server. Either way the caller neither
    bumps nor decrements: the write that moved the row owns both. The
    ``updated_at`` stamp lives here with the flip so the two cannot drift apart.
    """

    server.desired_state = DesiredState.STOPPED
    server.updated_at = at
    return await uow.servers.update_lifecycle(
        server,
        expected_from=DesiredState.RUNNING,
        expected_assigned_worker_id=server.assigned_worker_id,
    )


def _reflect_release(server: Server, snapshot: _FinalSnapshot) -> None:
    """Reflect a release that landed onto the entity a stop returns (#4066 review).

    A release clears the hydrate mark and the recorded refusal with the
    assignment, so the response does not show either on a server no Worker holds.
    It shows what the release recorded of the final snapshot (issue #3977), or
    cleared of the hold (issue #4007), and the mark of a torn set (issue #3204),
    which the release writes only where none is set.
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


async def _load(
    uow: UnitOfWork, community_id: CommunityId, server_id: ServerId
) -> Server:
    server = await uow.servers.get_by_id(server_id)
    if server is None or server.community_id != community_id:
        raise ServerNotFoundError(str(server_id.value))
    return server


def _skips_hydrate(
    held: int | None,
    held_recorded: bool,
    store: StoreStamp,
    worker_id: WorkerId,
    server_id: ServerId,
) -> bool:
    """:func:`may_skip_hydrate`, logging a skip below the store's generation.

    That skip is the Worker's own publish whose answer it never got (issue
    #4005): the store's stamp names it as the publisher, from the generation it
    holds, which the API recorded in the Worker's current registration.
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
    """The audit row of a ``running`` write that adopts a live instance (#4728).

    The write clears the row's ``awaiting_hydrate``, set while its Worker is
    not known to hold the store's working set. From then on the instance's
    snapshots publish the working set it runs over the store, which may
    overwrite a restore or file edit made before the start (issue #4004). Both
    writers of ``running`` record it: ``StartServer._record_running`` and the
    state sink, for a Worker's report. ``_launch`` clears the mark before it
    sends a start, so a start's own instance records no row, except where a
    re-sent start that hydrates has marked the server again (CONTROL_PLANE.md
    Section 5).
    """

    return AuditEvent(
        operation=SERVER_ADOPT_INSTANCE,
        outcome=Outcome.SUCCESS,
        actor_id=actor_id,
        community_id=server.community_id.value,
        target_type=TARGET_SERVER,
        target_id=server.id.value,
    )


async def _clear_applied_group_files(
    uow: UnitOfWork, server_id: ServerId, marks: list[PendingGroupSync]
) -> None:
    """Clear the marks of player files a launch's edits applied (issue #3271).

    Called once the Worker has answered that the launch carrying them succeeded:
    the files are then in the working set the server runs. Token-guarded, so a
    group change committed since they were read stays owed.
    """

    if not marks:
        return
    async with uow:
        await uow.groups.clear_sync_pending(server_id, marks)
        await uow.commit()


def stopped_intent_action(server: Server, control_plane: ControlPlane) -> str | None:
    """The convergence a ``desired=stopped`` row is owed, or ``None`` for none.

    ``"redispatch_stop"`` or ``"clear_stale_assignment"`` — the :class:`StopServer`
    method that converges the row. The one selection both callers share: the
    reconciler, which runs it once the row's grace has lapsed, and an operator
    stop of an already-stopped-intent row (issue #3491), which runs it now.
    """

    # The reconciler's list_reconcilable returns observed=running (stop never
    # delivered), observed=stopped+assigned (a stop wedged mid final-snapshot,
    # issue #847 bug 2), observed=unknown+assigned (a stop interrupted
    # mid-flight, issue #1599), observed=crashed+assigned (the process died
    # on its own under a stop intent, issue #2439), and
    # observed=stopping+assigned (a stop whose dispatch failed after the worker
    # emitted stopping, issue #2452).
    if server.assigned_worker_id is None:
        return None
    if server.observed_state in (ObservedState.STOPPED, ObservedState.CRASHED):
        # The process is gone either way, so the owed work is the RELEASE half
        # of the stop path, not another stop dispatch: re-drive the final
        # snapshot (if the Worker is connected, issues #1004/#2439) then clear
        # the assignment. It runs even when the Worker is gone — the snapshot is
        # skipped but the clear proceeds, exactly the crash case it recovers.
        # A stop dispatch would only take the long way round for
        # observed=crashed: the Worker forgot the crashed instance, so it
        # answers SERVER_NOT_FOUND — which since issue #2448 runs this same
        # snapshot-then-release leg rather than dropping the crash-window world.
        return "clear_stale_assignment"
    if server.observed_state in (ObservedState.UNKNOWN, ObservedState.STOPPING):
        # Issue #1599 (unknown): an API restart or worker disconnect interrupted
        # a stop mid-flight. Issue #2452 (stopping): the stop's DISPATCH failed
        # after the worker emitted stopping on entry to its Stop, and neither of
        # the worker's Stop failure paths emits again, so no terminal report
        # follows. Both leave a wedge whose owed work is the same: if the worker
        # is connected, redispatch the stop — for #2452 that retries the stop for
        # real (reaching the orphan branch of the worker's takeStoppableReserve,
        # which is also what retires the worker-side orphan record). If the
        # worker is gone there is nobody to command, so clear the assignment
        # (DB-only, same as the stopped wedge) — for #2452 that also converges
        # observed to unknown, so the released row is at rest instead of
        # stranded at (stopped, stopping, unassigned). No final snapshot on
        # either: the process may still be alive, so there is no settled
        # working set.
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
    present in the content-addressed pool (download + verify + store on first need)
    and its content key recorded on the server. The ensure runs *before* the
    placement/dispatch path, inside the lifecycle lock and transaction and after
    the EULA and owed player-file writes, so a download/verify failure fails the
    start with no Worker placed and no desired-state flip. The working set keeps
    the EULA and player-file writes made before it.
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
    # right before it sends (issue #3739, ``stop_intents.py``). Process-wide in
    # production, shared with every StopServer and the drain; the private default
    # only serves the call sites (unit tests) that never race a stop.
    stop_intents: StopIntentCounter = field(default_factory=StopIntentCounter)
    # Held across an intent's count read and commit, and across a revert's check
    # and write (issue #3741, ``start_intent_lock.py``). Process-wide in
    # production, shared by every StartServer and the drain; the private default
    # only serves the call sites (unit tests) that never race a second start or a
    # drain of one server.
    start_intent_lock: StartIntentLock = field(default_factory=StartIntentLock)
    # Which Worker holds nothing for each server (issue #4312, ``nothing_held.py``):
    # a start forgets its server's mark as it is enqueued. Process-wide in
    # production, shared with the snapshot scheduler and every StopServer; the
    # private default only serves the call sites (unit tests) that read no mark.
    nothing_held: NothingHeld = field(default_factory=NothingHeld)
    # The RCON password of the server.properties seed each start carries (issue
    # #2826, ``_launch``).
    token_generator: Callable[[], str] = field(default=new_rcon_password)
    # Where a start that adopts a live instance records it (issues #4004 and
    # #4728, ``_record_running``). Production wires the real recorder; the
    # default only serves the call sites (unit tests) that assert no audit row.
    audit: AuditRecorder = NullAuditRecorder()
    # The operator's ``memory_limit.max_mb``, which a server with no limit of its
    # own runs and is placed under (issue #4772), and which caps a stored limit
    # above it (issue #5042). ``None``: no ceiling, so a server with no limit runs
    # with none.
    max_memory_limit_mb: int | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        accept_eula: bool = False,
        actor_id: uuid.UUID | None = None,
    ) -> Server:
        # ``actor_id`` is the user whose start this is, for the audit row of an
        # adoption (issue #4004); ``None`` for a scheduled start.
        # A server of another community is not found before the lock (issue
        # #4220): the lock's 409 server_busy would say that it exists and that
        # another operation holds it.
        async with self.uow:
            await _load(self.uow, community_id, server_id)
        # Take the per-server lifecycle lock around the desired-state flip (issue
        # #827): an at-rest-gated operation (restore, delete, file edit) holds the
        # same lock for its whole check-mutate-commit, so this start blocks until
        # that operation releases — it cannot flip desired=running into the middle
        # of a Storage mutation. The lock is held only across the flip+commit, not
        # the post-commit dispatch: once the intent is durable the gated ops see
        # desired=running and 409, so the slow network launch needs no lock.
        async with self.lifecycle_lock.hold(server_id) as lock, self.uow:
            server = await _load(self.uow, community_id, server_id)
            if server.creation_incomplete:
                # A create seed or import that failed or was interrupted (issue
                # #4065): the working set is only what it wrote, so a hydrate
                # would launch that. Refused before the EULA write below. Every
                # other start path needs desired=running, which only this flip
                # sets, so this is the one check.
                raise ServerCreationIncompleteError(str(server_id.value))
            if server.deletion_incomplete:
                # A delete got past its prune and the row stayed (issue #4813):
                # the working set is only the kept final.tar.gz, and a launch
                # would make a new one that the retried delete packs over it.
                raise ServerPartlyDeletedError(str(server_id.value))
            if server.working_set_torn_worker_id is not None:
                # A Worker holds the working set torn (issue #3204): it would
                # refuse the launch, and another Worker would boot the store's
                # copy and leave the set behind. Refused whatever the server's
                # pin (issue #4096), before anything is written or placed. A
                # mark written after this read is met at the flip (issue #4809).
                raise WorkingSetTornError(str(server_id.value))
            if server.desired_state is DesiredState.RUNNING:
                raise InvalidLifecycleTransitionError(str(server_id.value))
            if server.assigned_worker_id is not None:
                # A stop still holds the assignment for its final snapshot (issue
                # #847). Refuse now, with the conflict the unassigned-only
                # compare-and-set below would answer, instead of carrying on to
                # it: the snapshot's deferred clear takes no lifecycle lock, so it
                # can release the row while this start provisions its JAR, and the
                # compare-and-set would then succeed for a start that skipped the
                # owed player-file regeneration below — launching the stale file
                # (issue #3223).
                raise LifecycleTransitionConflictError(str(server_id.value))
            # The EULA write and the owed player-group files below are in-place
            # working-set writes (issue #3927).
            await lock.ensure_held()
            # EULA gate: starting without acceptance would crash the Minecraft
            # process immediately ("You need to agree to the EULA").
            if accept_eula:
                # eula.txt: a fixed root name the member-name rule admits, so this write
                # does not ask it (issue #4008).
                await self.file_store.write_file(
                    community_id=community_id,
                    server_id=server_id,
                    rel_path="eula.txt",
                    content=b"eula=true\n",
                )
            else:
                await self._check_eula(community_id, server_id)
            # Make the player-group file changes this server is owed (issue #3223):
            # an OP / whitelist change made while it ran could not be written then,
            # and nothing else applies it — a hydrate only ships what the store
            # holds. This is the safe point. The lifecycle lock is held, and the
            # server was read unassigned above, so no final snapshot is in flight
            # (a stop keeps the assignment until its snapshot settles, issue
            # #847): the write lands on the settled working set and nothing
            # publishes over it. It is also BEFORE the skip-hydrate decision
            # below: the write advances the store generation (issue #889), so a
            # Worker still holding the previous run's scratch reads as stale and
            # hydrates instead of booting the pre-edit file. A storage failure
            # raises here, before the flip, so the server is not started with a
            # file known to be stale.
            owed_group_files = await regenerate_pending_group_files(
                self.uow,
                self.file_store,
                community_id=community_id,
                server_id=server_id,
            )
            # Ensure the resolved JAR is pooled BEFORE placement/dispatch (FR-VER-3):
            # a download/verify failure fails the start here, before a Worker is
            # placed or the desired state flipped. The ensure resolves the latest
            # build from the catalog and downloads only when the source fingerprint
            # changed (issue #1676).
            # The #1676 check below compares the resolved JAR with the one last
            # known to be on the Worker, not with the recorded key: a start
            # records that before its hydrate, which may fail or be skipped
            # (issue #3891).
            delivered_key = server.config.get(JAR_DELIVERED_CONFIG_FIELD)
            provisioned = await self._ensure_jar(server)
            worker_id = await self._place(server)
            server.desired_state = DesiredState.RUNNING
            server.assigned_worker_id = worker_id
            config = {**server.config, JAR_KEY_CONFIG_FIELD: provisioned.key}
            if provisioned.source is not None:
                config[JAR_SOURCE_CONFIG_FIELD] = provisioned.source
            server.config = config
            server.updated_at = self.clock.now()
            # Any failure across the CAS+commit window — a raising update_lifecycle or
            # commit, the lost-race abort, or this task being cancelled at an await,
            # including the wait for the start-intent lock — must release the
            # placement reservation (the slot _place tentatively took, #778), or it
            # leaks permanently: a never-committed server id never appears in the
            # authoritative tally, so no reconnect rebuild ever reclaims it. A client
            # disconnect does not cancel this task: on the shipped uvicorn (h11) and
            # Starlette ``BaseHTTPMiddleware`` stack, a disconnect reaches only a
            # handler that reads the request body (issue #3950). Releasing on an
            # ambiguous commit failure is safe: if the commit actually landed, the
            # committed count undercounts by one until the reconnect rebuild, exactly
            # the recovery _compensate's docstring already relies on.
            try:
                # The flip assumes the at-rest row this start read under the lock,
                # and the JAR provisioning above can be slow (issue #3927).
                await lock.ensure_held()
                # From the count read to the commit (issue #3741,
                # ``start_intent_lock.py``): a failed start's revert holds the same
                # lock from its check to its write, so this intent cannot land in
                # between, and the count read here already holds the revert's bump.
                async with self.start_intent_lock.hold(server_id):
                    # Read before this start's intent exists (issue #3739): a stop can
                    # only withdraw the intent after the compare-and-set below lands,
                    # so its bump always comes after this read. Read after the
                    # commit, a stop and a newer start on the same Worker could both
                    # fit in before it.
                    stop_intent_count = self.stop_intents.current(server_id)
                    # The torn mark again, under the row's lock (issue #4809): a
                    # Worker's registration may have marked the server since the
                    # read above, while the JAR was ensured, and the
                    # compare-and-set below does not look at the mark. Nothing is
                    # placed or dispatched, but the EULA and the owed player-group
                    # files above may be written.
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
                        # A concurrent start won the compare-and-set: the row is
                        # already running/assigned. Abort before dispatch or any
                        # committed count change so the lost race causes no double
                        # placement (FR-SRV-2).
                        raise LifecycleTransitionConflictError(str(server_id.value))
                    await self.uow.commit()
                    # Confirm the placement reservation as a committed assignment now
                    # the intent is durable (#778); a no-op if a reconnect rebuild
                    # already counted this row. Confirm HERE — inside the
                    # transaction, immediately after the commit returns and with no
                    # await in between (a sync registry call) — not after the ``async
                    # with`` block: the UoW ``__aexit__`` awaits rollback()/close(),
                    # suspension points outside this try/except where a
                    # CancelledError (or a post-commit teardown error) would leave
                    # the committed reservation neither confirmed nor released,
                    # leaking it permanently (#840).
                    self.control_plane.increment_assignment(
                        worker_id=worker_id, server_id=server_id
                    )
            except (Exception, asyncio.CancelledError):
                self.control_plane.release_reservation(
                    worker_id=worker_id, server_id=server_id
                )
                raise

        # Generation-gated skip-hydrate (#1007): the placed Worker may already
        # hold a working set at least as fresh as the store (such as the scratch
        # a same-worker stop left behind when its final snapshot failed or never
        # arrived, or the one a start hydrated before its launch failed; a final
        # snapshot that publishes removes the scratch, issue #841), or the
        # lineage of the store's generation when it published that
        # generation itself and lost the answer, in the registration the API
        # recorded its held generation in (issue #4005). Hydrating would
        # unpack the snapshot OVER the Worker's newer scratch, rolling back region
        # data while playerdata survives. Check the held generation exactly as
        # redispatch_start does (#763).
        # The store read waits for a publish already past its assignment fence
        # (issue #3552). A final snapshot that failed at the Worker's deadline
        # released the hold, but its upload can still be committing, and its fence
        # passed while nobody was assigned. Read before that publish, the
        # generation would let this Worker skip the hydrate and run on the world
        # that publish replaces. The assignment committed above, so the fence
        # refuses any publish that reaches it after this read.
        # A failure of these reads (a transient Storage error on
        # ``current_stamp``) is a PRE-dispatch failure: no start command has
        # been sent, so the committed intent compensates back exactly as a failed
        # hydrate does (issue #2001). Without it the caller sees "start failed"
        # while desired=running survives and the reconciler starts the server a
        # grace window later.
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
            # The JAR updated but the Worker holds a fresh working set (issue
            # #1676).  World safety wins: skipping hydrate avoids rolling back
            # region data.  The row records the new key, and only a hydrate
            # delivers it, so each start that skips the hydrate until then warns
            # again (issue #3891).  One comes once the scratch is gone (a clean
            # stop's final snapshot removes it), on another Worker, or after a
            # store write moves the store past the held set before a start.  A
            # publish from the running set does not do it: the Worker declares the
            # generation it published, so held still equals store (issue #4046),
            # and one whose answer was lost leaves the store's stamp naming the
            # Worker's own publish from what it holds (issue #4005).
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
            )
        except LifecycleTransitionConflictError:
            # The intent is no longer this start's (see ``_launch``): the write that
            # moved it owns the row and its load, so there is nothing to revert.
            raise
        except SnapshotUploadInFlightError:
            # The wait for this Worker's upload ran out before the hydrate was sent
            # (issue #3950). Keep the Worker, as for a hydrate refused BUSY below,
            # so the reconciler retries the start on it. On the #2499 replay the
            # start was sent already, which keeps the Worker as it is.
            if not dispatch.attempted:
                await self._record_unknown(
                    server, worker_id, owe_again=owed_group_files
                )
            raise
        except Exception as exc:
            # A timeout/lost-response AFTER the start was sent (dispatch.attempted)
            # MAY have been applied by the Worker (issue #773, mirroring #101's fix
            # to place_and_start): keep desired=running and the assignment so the
            # reconciler redispatches to the SAME Worker, where an INVALID_STATE
            # resolves it as already-running. Compensating here would orphan a live
            # instance and let a later start place a second one on a different
            # Worker. Only a PRE-dispatch failure never reached the Worker, so the
            # committed intent is safe to compensate: a hydrate the Worker was not
            # connected for, or the re-read before the send raising (a database
            # error, issue #3741). A hydrate that reached the Worker and got no
            # answer keeps the Worker instead (issue #3923), as one refused BUSY does
            # below: the lost answer may have said an instance runs there.
            if not dispatch.attempted and _unanswered_hydrate(exc):
                await self._record_unknown(
                    server, worker_id, owe_again=owed_group_files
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
            # runs, so their marks clear only here (issue #3901). A start that ends
            # any other way, cancelled or interrupted included, leaves them owed.
            await _clear_applied_group_files(self.uow, server_id, owed_group_files)
            return server
        if outcome.status is CommandStatus.INVALID_STATE:
            # The Worker refused the START, or its HYDRATE, because an instance for
            # this server is ALREADY live on the assigned Worker. That is the code's
            # ONLY meaning on a start or a hydrate (instancemanager's reserve()): a
            # pending failed-stop orphan — the other state that gate refuses —
            # answers BUSY since issue #2476, precisely because it is NOT evidence of
            # a live instance, and no other condition reaches INVALID_STATE here. So
            # converging observed=running off this code is unconditionally sound;
            # before that split it was not, and a dead orphan's refusal wedged the row
            # at a false running (issue #2467).
            # Compensating here (desired=stopped + unassign) would orphan that live
            # instance: its StatusChange(running) is dropped at the ownership guard
            # once unassigned, the row wedges at
            # desired=stopped/observed=running/unassigned (which the reconciler skips
            # forever), and a later start would place a SECOND instance on a different
            # Worker (issue #773/#774, and #3865 for the refused hydrate). So converge
            # exactly as redispatch_start does (#213): record observed=running and
            # KEEP desired=running + the assignment.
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
                owe_again=owed_group_files,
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
            # The Worker refused the START with BUSY, which means one of two unsettled
            # states — another mutating lifecycle command for this id is already in
            # flight (issue #824), or the Worker holds a failed-stop orphan its
            # converger is still resolving (issue #2476). Both say the same thing:
            # the outcome is UNKNOWN and this exact start will be accepted later.
            # Unlike INVALID_STATE (a settled "already running"), we MUST NOT converge
            # observed=running here — the raced original may still FAIL, and the orphan
            # may be a process that is already dead. So neither record-running nor
            # compensate: KEEP desired=running + the assignment, and raise so the
            # caller sees a retryable conflict. A later reconcile tick takes the
            # redispatch_start path to the SAME Worker once the Worker settles (a
            # genuine success then emits a StatusChange; a failure leaves the row
            # diverged for the next retry). A PRE-dispatch BUSY, a hydrate refused
            # for either reason, keeps the Worker too, in the arm below.
            #
            # UNAVAILABLE and EXPIRED keep it the same way (issue #3923), as
            # ``place_and_start`` does: neither proves that nothing of the server
            # runs there. An UNAVAILABLE start may have left a container the driver
            # could not end, and an EXPIRED one may have waited behind a restart of
            # the server. The #2499 replay's hydrate, sent after the start, is kept
            # on these answers too.
            raise failure
        if (
            not dispatch.attempted
            and outcome.status in _HYDRATE_REFUSALS_KEEPING_THE_WORKER
        ):
            # The Worker refused the HYDRATE with an answer that leaves an instance
            # of this server there possible (issue #3890). Compensating would let a
            # later start place it on another Worker while that instance runs. So
            # keep desired=running and the assignment for the reconciler's
            # redispatch_start to this Worker, and record what is known.
            await self._record_unknown(server, worker_id, owe_again=owed_group_files)
            raise failure
        # A failed transfer's ``swap_began`` is not read here, unlike in
        # ``redispatch_start`` (issue #4041). The row's mark is this placement's
        # own, and the release below clears it. A row the release skips, because a
        # stop or drain withdrew the intent, keeps that mark: this Worker never
        # hydrated under the placement, and clearing it would let the final
        # snapshot publish a stale or absent scratch over the store (#3890).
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

        The reconciler's compensation-failure orphan path (issue #101): the start
        intent already committed (``desired_state=running``) but the server has no
        assigned Worker, so the normal placement+dispatch never completed. This
        reuses the placement, CAS-assignment, load-increment, and hydrate-then-start
        dispatch of :meth:`__call__`; only the entry guard differs (desired is
        already running, the server is unassigned) and the failure handling does NOT
        revert the desired state — the running intent is authoritative and was not
        created here. Raises the same typed errors as a normal start.

        Assignment stickiness after dispatch (the invariant this path guarantees):
        ONCE A START COMMAND HAS BEEN SENT FOR A SERVER, THE RECONCILER NEVER PLACES
        IT ON A DIFFERENT WORKER until the assignment is cleared by an authoritative
        path, a stop's release (a Worker disconnect does not clear it). So the
        failure handling keys on WHERE the launch failed:

        - Before the start command was dispatched (placement, jar provisioning, a
          failed hydrate) -> safe: ``_unassign`` so a later tick re-places. No start
          ever reached a Worker, so re-placing elsewhere cannot double-start. Five
          exceptions keep the assignment. The re-read just before the send raising
          (a database error, issue #3741): the hydrate succeeded, so the
          assignment is kept for a re-send to the same Worker (see ``_launch``).
          A hydrate refused ``INVALID_STATE`` (issue #3865): the Worker
          already runs an instance of the server, so re-placing elsewhere WOULD
          double-start. That one records observed=running, as
          ``redispatch_start`` does, and returns. And a hydrate refused ``BUSY``,
          ``UNAVAILABLE`` or ``EXPIRED`` (issue #3890): the Worker may run an
          instance, so re-placing elsewhere MAY double-start. That one records
          observed=unknown and raises, and the next tick retries this Worker. And
          a wait for the Worker's uploads that used the hydrate budget (issue
          #3950): no hydrate was sent, and the server stays on this Worker so
          that the retry's hydrate serves what the upload publishes. That one
          records observed=unknown and raises as well, and the next tick retries
          this Worker. And a hydrate that got no answer (issue #3923), kept as a
          refused ``BUSY`` one is.
        - After the start was dispatched (a failed outcome, or a timeout/lost-response
          ``WorkerUnavailableError`` — the command MAY have been applied) -> KEEP the
          assignment. Subsequent ticks then take the ``redispatch_start`` path to the
          SAME Worker, where an ``INVALID_STATE`` (already running) resolves the
          lost-response case as converged. Re-placing elsewhere here is the bug: the
          Worker's double-start guard is per-process, so two Workers = two live
          instances of one server.
        """

        async with self.lifecycle_lock.hold(server_id) as lock, self.uow:
            server = await _load(self.uow, community_id, server_id)
            if (
                server.desired_state is not DesiredState.RUNNING
                or server.assigned_worker_id is not None
            ):
                # Not an orphan (already assigned, or no longer desired-running):
                # nothing for this path to reconcile.
                raise InvalidLifecycleTransitionError(str(server_id.value))
            if server.working_set_torn_worker_id is not None:
                # Held until a platform admin clears it (issue #3204), as in
                # ``__call__``. The reconciler selects no marked row; this covers
                # a mark written since it read the row, and the flip covers one
                # written after this read (issue #4809).
                raise WorkingSetTornError(str(server_id.value))
            # Make the owed player-group file changes first, as ``__call__`` does
            # (issue #3223): this path always hydrates, so the store is what gets
            # launched. No Worker holds an unassigned server, so no snapshot can
            # publish over the write. Nor can the Worker placed below before its
            # hydrate lands, even when a refused hydrate keeps it (issue #3890):
            # the placement marks the row ``awaiting_hydrate``. The lifecycle lock,
            # which this path takes for it, keeps a second placement of the same
            # orphan from interleaving. A storage failure raises before a Worker is
            # placed.
            # The owed files are in-place working-set writes (issue #3927).
            await lock.ensure_held()
            owed_group_files = await regenerate_pending_group_files(
                self.uow,
                self.file_store,
                community_id=community_id,
                server_id=server_id,
            )
            provisioned = await self._ensure_jar(server)
            worker_id = await self._place(server)
            server.assigned_worker_id = worker_id
            config = {**server.config, JAR_KEY_CONFIG_FIELD: provisioned.key}
            if provisioned.source is not None:
                config[JAR_SOURCE_CONFIG_FIELD] = provisioned.source
            server.config = config
            server.updated_at = self.clock.now()
            # Release the placement reservation on any failure across the CAS+commit
            # window — a raising update_lifecycle or commit, the lost-race abort, or a
            # task cancellation at an await, including the wait for the start-intent
            # lock — so the tentatively-taken slot (#778) does not leak permanently
            # (a never-committed server id never enters the authoritative tally, so
            # no reconnect rebuild reclaims it). Releasing on an ambiguous commit
            # failure is safe: a landed commit undercounts by one until the reconnect
            # rebuild, the recovery this path already relies on.
            try:
                # As in ``__call__`` (issue #3927).
                await lock.ensure_held()
                # From the count read to the commit, as in ``__call__`` (issue
                # #3741).
                async with self.start_intent_lock.hold(server_id):
                    # Read before this placement's intent exists, as ``__call__``
                    # does (issue #3739).
                    stop_intent_count = self.stop_intents.current(server_id)
                    # The torn mark again, as in ``__call__`` (issue #4809).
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
                        # committed count change so the lost race causes no double
                        # placement.
                        raise LifecycleTransitionConflictError(str(server_id.value))
                    await self.uow.commit()
                    # Confirm the placement reservation as a committed assignment now
                    # the intent is durable (#778); a no-op if a reconnect rebuild
                    # already counted this row. Confirm HERE — inside the
                    # transaction, immediately after the commit returns and with no
                    # await in between (a sync registry call) — not after the ``async
                    # with`` block: the UoW ``__aexit__`` awaits rollback()/close(),
                    # suspension points outside this try/except where a
                    # CancelledError (or a post-commit teardown error) would leave
                    # the committed reservation neither confirmed nor released,
                    # leaking it permanently (#840).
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
            )
        except WorkerUnavailableError as exc:
            # A timeout/lost-response AFTER the start was sent (dispatch.attempted)
            # MAY have been applied by the Worker: keep the assignment so the next
            # tick redispatches to the SAME Worker (stickiness invariant). Only a
            # pre-dispatch unavailable is safe to unassign, and not a hydrate that
            # got no answer (issue #3923): it is kept as in ``__call__``.
            if not dispatch.attempted and _unanswered_hydrate(exc):
                await self._record_unknown(
                    server, worker_id, owe_again=owed_group_files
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
            # Kept on this Worker for the next tick, as ``__call__`` keeps it
            # (issue #3950). This path always hydrates, so nothing was sent yet.
            await self._record_unknown(server, worker_id, owe_again=owed_group_files)
            raise
        if not outcome.success:
            if not dispatch.attempted and outcome.status is CommandStatus.INVALID_STATE:
                # The placed Worker refused the HYDRATE because it already runs an
                # instance of this server (issue #3865): the code's only meaning on
                # a hydrate, as ``__call__``'s arm explains. Placement cannot know
                # that, so unassigning would let a later tick place the server on
                # another Worker while this instance runs. Keep this Worker and
                # converge as redispatch_start does, owing again the player files
                # this placement regenerated for a launch that did not happen.
                # Nothing failed, so this returns, and the reconciler counts no
                # failure.
                await self._record_running(
                    server,
                    worker_id,
                    answered_at=outcome.answered_at,
                    # No user is behind the reconciler's placement.
                    actor_id=None,
                    owe_again=owed_group_files,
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
            # possible (issue #3890): then keep the Worker, as ``__call__`` does.
            # As there, a failed transfer's ``swap_began`` is not read (issue
            # #4041): the mark is this placement's own, and clearing it would let
            # a final snapshot publish a stale or absent scratch (#3890).
            if not dispatch.attempted:
                if outcome.status in _HYDRATE_REFUSALS_KEEPING_THE_WORKER:
                    await self._record_unknown(
                        server, worker_id, owe_again=owed_group_files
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
        # As in ``__call__`` (issue #3901).
        await _clear_applied_group_files(self.uow, server_id, owed_group_files)
        return server

    async def redispatch_start(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        store: StoreStamp | None = None,
    ) -> Server:
        """Re-send the start to an assigned, desired-running server.

        Presence-gated skip-hydrate (issue #696): a same-worker restart starts on
        the Worker's EXISTING working set when the Worker reports it still holds it
        (its persistent scratch is the live, newer copy), and only hydrates first
        when the Worker does NOT report holding it (a fresh/wiped scratch). The
        unconditional hydrate this path used to do rolled the world back to the last
        snapshot on every restart by clobbering the newer scratch.

        The reconciler's stale-intent path (issue #101): the start intent committed
        and a Worker is assigned, but the launch was never sent (crash between
        commit and dispatch) or the Worker is not actually running it. The intent
        and assignment stand; only the dispatch is replayed, so this changes no DB
        row but the ``awaiting_hydrate`` mark — set before a hydrate, as a
        placement sets it, and put back as it was when that hydrate cannot have
        replaced the Worker's working set (issue #4024; a failed transfer only
        when the Worker said its swap did not begin, issue #4041), or cleared by
        ``_launch`` once it lands (issue #3890), and the delivered JAR ``_launch``
        records then (issue #3891) — and on failure it reverts nothing
        else (a later reconcile tick retries under backoff). The placement load was
        already counted on the original assignment, so it is not incremented
        again.

        An ``INVALID_STATE`` outcome means the Worker is already running the server
        (the hydrate/start guards reject a live instance): the divergence is in fact
        resolved, so we treat it as success rather than flipping the authoritative
        running intent to stopped. Any other failure raises for the next tick.

        The player-group files the server is owed ride the start (issue #3271): the
        Worker writes them into the working set it launches, the one it holds or the
        one the hydrate just gave it, and writes nothing while an instance runs.
        Nothing is written to the store. Their marks clear only when the start
        succeeds; on any other answer they stay owed, and the next launch writes the
        same files again.

        On the ``INVALID_STATE`` convergence we MUST record observed=running (issue
        #213): the Worker performed no transition, so it will never emit a
        StatusChange to repair the cached observed state — without this write the
        row stays diverged (e.g. observed=unknown after an API restart) and the
        reconciler re-selects and redispatches it every tick forever. We do not
        unassign: the instance is live and keeps its Worker (mirror of the genuine
        success path, which the Worker's StatusChange(running) already covers, so it
        writes nothing here). A write that clears the row's ``awaiting_hydrate``
        records the adoption, with no actor (issue #4728, :meth:`_record_running`).

        That convergence is unconditionally sound because "already running" is the
        code's only meaning on either leg. This arm is deliberately NOT gated on
        whether the start was reached, so it also converges a refused HYDRATE — and
        until issue #2476 the hydrate guard answered ``INVALID_STATE`` for a pending
        failed-stop orphan too, which is where a row whose process was already dead
        acquired a permanent false ``observed=running`` (issue #2467): a converged row
        is settled, so this method never ran for it again. The orphan now answers
        ``BUSY``, handled by the arm below.
        """

        # Read before the load that finds the intent (issue #3739). Another start
        # committed it, so a stop of it may already be under way. A stop bumps only
        # once its commit has returned, so a bump made before this read belongs to
        # a commit the load below sees.
        stop_intent_count = self.stop_intents.current(server_id)
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
            if (
                server.desired_state is not DesiredState.RUNNING
                or server.assigned_worker_id is None
            ):
                raise InvalidLifecycleTransitionError(str(server_id.value))
            if server.working_set_torn_worker_id is not None:
                # Held until a platform admin clears it (issue #3204), as in
                # ``place_and_start``.
                raise WorkingSetTornError(str(server_id.value))
            worker_id = server.assigned_worker_id
            owed_marks, owed_edits = await render_pending_group_files(
                self.uow, server_id
            )

        # Generation-gated skip-hydrate (issue #763, generalizing #698): a
        # same-worker restart must NOT hydrate-clobber a live, newer working set, but
        # MUST hydrate a stale one. Compare the generation the assigned Worker reports
        # holding against the authoritative store stamp: skip the destructive
        # hydrate only when the Worker holds a generation at least as fresh as the
        # store (its scratch is at least as new as the last snapshot), or the one
        # the store's stamp names as the base of the Worker's own publish of the
        # store's generation, whose answer it lost, when the API recorded it in
        # the Worker's current registration (issue #4005). Hydrate when
        # the Worker reports NOTHING held (None — a fresh/wiped/GC'd scratch, or a
        # Worker too old to report) OR holds a STALE generation (presence at an older
        # generation, e.g. an A->B->A leftover scratch B has since advanced past) —
        # never silently boot an empty/absent/stale working set.
        #
        # The threshold is Storage's authoritative stamp, read straight from
        # Storage (the single source of truth). The generation advances
        # atomically with the working set it names, so there is no lag window in which
        # a Worker holding the prior generation could satisfy held >= store and
        # WRONGLY skip a hydrate it needs — a #696-class world rollback.
        #
        # ``store`` may be supplied by the reconciler, which already read it to
        # pick this redispatch's grace (issue #999). Reusing that exact stamp —
        # rather than reading a second time — keeps the grace decision and this
        # skip-hydrate decision from being made from different generations, which a
        # store bump between two reads could otherwise cause: hydrating under the
        # short held-start grace granted for a command-only start (issue #2482). When
        # called without it (the direct/non-reconciler path), read it here as before.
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
            # hydrate, as after a placement (issue #4024): mark the row before the
            # wait for its uploads in ``_launch``, so that one arriving after the
            # wait is refused rather than committed over the hydrated set. Only
            # while the intent is still this one's, as the clear in ``_launch``
            # checks: a stop and a newer start may have hydrated and cleared the
            # mark on this Worker since the load above.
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
                edits=owed_edits,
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
            await _clear_applied_group_files(self.uow, server_id, owed_marks)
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
            # transfer failed before the swap, as the Worker said (issue #4041). One
            # that did not say, an older Worker's, may have swapped.
            await self._unmark(marked, worker_id, stop_intent_count)
        if outcome.status is CommandStatus.INVALID_STATE:
            # No user is behind the reconciler's re-sent start.
            await self._record_running(
                server, worker_id, answered_at=outcome.answered_at, actor_id=None
            )
            return server
        if outcome.status is CommandStatus.BUSY:
            # A BUSY start (or hydrate) means the Worker is in one of two UNSETTLED
            # states — another mutating lifecycle command for this id is already in
            # flight (issue #824), or it holds a failed-stop orphan its converger is
            # still resolving (issue #2476) — NOT the settled "already running"
            # INVALID_STATE above. So we must NOT record observed=running: if the
            # raced original later FAILS, or the orphan turns out to be a process
            # that already died, the server is down and a speculative
            # observed=running would stick (the reconciler never re-selects it).
            # Raise instead, changing no row; the assignment and running intent
            # stand, so a later reconcile tick retries the redispatch once the Worker
            # settles. The row sits honestly diverged meanwhile — WARN noise at the
            # reconciler's tick cadence (a BUSY start is not counted toward its
            # backoff, issue #3209), the deliberate trade for never lying about it.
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
        edits: Sequence[FileEdit] = (),
    ) -> CommandOutcome:
        """Hydrate the working set then dispatch the launch; return the outcome.

        ``dispatch`` is an optional marker the caller passes to learn whether the
        start command was actually *sent* to the Worker — the dispatch boundary the
        orphan-placement path keys its failure handling on (issue #101). It is
        flipped to ``attempted`` immediately before ``control_plane.start`` is
        called, so the caller can read it in BOTH the normal-return path and the
        ``except WorkerUnavailableError`` path: a timeout/lost-response on the start
        call means the command MAY have reached the Worker, and the marker reflects
        that even though the exception unwinds past this method.

        Hydrate the working set BEFORE the launch (FR-DATA-4): the API drives a pull
        of the authoritative working set from Storage to the Worker's scratch, then
        the Worker launches against it. A server with no published working set
        and no resolved JAR in the pool is a 204 (the Worker unpacks nothing,
        leaves the rest of its working dir as it is and records generation 0), so
        this is not an error. The failing step's outcome is
        returned (a failed hydrate short-circuits the launch); a
        :class:`WorkerUnavailableError` propagates. Compensation/cleanup policy is
        the caller's — this helper writes no DB row but the ``awaiting_hydrate``
        mark (issue #3890, below) and the delivered JAR a hydrate that lands
        records (issue #3891, below) — so the normal start and the reconciler's
        re-dispatch paths can each react differently to a failure.

        Just before the start is sent, the server row is re-read in its own unit of
        work (issue #3737), and ``stop_intent_count`` is compared with the server's
        count now (issue #3739, ``stop_intents.py``). The caller read that count
        before the intent this launch serves existed. If a stop intent committed
        meanwhile, the row now names another Worker, or the count moved, this raises
        :class:`LifecycleTransitionConflictError` without sending the start. Every
        caller lets it propagate as is: the write that withdrew the intent owns the
        decrement and the release, so nothing is compensated. The same re-read runs
        after the wait for the Worker's uploads (issue #3950), before the hydrate.

        ``skip_hydrate`` SKIPS the hydrate and goes straight to start (issue #696).
        Both ``__call__`` and ``redispatch_start`` perform a generation-gated check
        (#763/#1007): when the placed Worker reports holding a generation at least as
        fresh as the store, or, recorded in its current registration, the one the
        store's stamp names as the base of the Worker's own publish of the store's
        generation (issue #4005), hydrating would
        unpack the last authoritative snapshot over the Worker's newer scratch and
        roll the world back. Only
        ``place_and_start`` (orphan re-placement) always hydrates — the Worker was
        freshly placed and may have an empty/absent scratch.

        A skipped hydrate the Worker then REFUSES the start over — because the working
        set it was told to reuse is not on its disk — is replayed here with the full
        hydrate (issue #2499). That refusal is the only launch-time evidence the held
        inventory can be wrong, so both skip_hydrate callers recover through this one
        site rather than each failing their own way.

        A hydrate that SUCCEEDS refreshes the held-working-set inventory (issue #2477)
        so the generation-gated check above, and the reconciler's short held-start
        grace (#999), see what the Worker holds now rather than only what it
        advertised at registration. A published snapshot advances the store past the
        recorded generation, so this entry alone would age back to "stale" at the first
        snapshot after a start; it no longer does, because a publish on which the Worker
        DECLARED it still holds the tree records the new generation in turn (issue
        #2481, recorded in the control-plane adapter). See ``record_held_generation``
        for both proof events and why only the Worker can supply the second.

        ``edits`` ride the start (issue #3271), the #2499 replay's too, which
        writes them into the working set its hydrate gave the Worker.
        """

        if not skip_hydrate:
            # Wait first for this Worker's snapshot uploads of the server that are
            # still in flight (issue #3950). The Worker's command can end at its
            # deadline, or the Worker restart, while the API holds the whole body
            # and goes on committing it. Hydrated before that commit, the Worker
            # would run on the older generation, and the commit would then publish
            # a world that run does not contain; after it, the hydrate serves it.
            # Only this Worker's uploads: the commit-time fence refuses another
            # Worker's while this one is assigned. Every caller runs this outside
            # the lifecycle lock and its unit of work, and the wait holds nothing
            # an upload needs. A skipped hydrate does not wait: the Worker runs
            # on the tree such an upload packed, or a newer one. An upload that
            # registers only after the wait is refused by the ``awaiting_hydrate``
            # mark, which every caller has set before it: the placement's commit,
            # ``redispatch_start`` (issue #4024) and the #2499 replay below.
            #
            # The wait and the hydrate share one deadline, the hydrate budget from
            # the moment the wait begins, measured on the monotonic clock, so the
            # hydrate gets what the wait left and the start's hydrate phase takes
            # no longer than it did. A hydrate that then runs out of time fails as
            # any hydrate timeout does. A wait that leaves no more than the
            # command expiry margin raises before anything is sent, since a
            # command handed that little is dropped unsent, and the Worker is not
            # hydrated over the upload: ``__call__`` and ``place_and_start`` keep
            # the server on this Worker, as for a hydrate refused BUSY, and
            # ``redispatch_start`` changes nothing, so the reconciler retries the
            # start here without placing it again.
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
            # conflict and send nothing, as the re-read before the start does
            # (below, which this mirrors): no hydrate goes to a Worker that may no
            # longer hold the server, and nothing is recorded or owed again for a
            # start the stop withdrew. Like that re-read it takes no lifecycle
            # lock: a stop takes none, so the lock would order nothing against
            # the write that withdraws the intent, and the row and the
            # stop-intent count are what tell.
            async with self.uow:
                current = await self.uow.servers.get_by_id(server_id)
            if current is None or not self._still_owns(
                current, worker_id, stop_intent_count
            ):
                raise LifecycleTransitionConflictError(str(server_id.value))
            # Read the authoritative generation BEFORE the transfer (issue #2477): the
            # data plane serves the store's generation at PULL time, and the counter is
            # monotonic (commit_snapshot, a restore #873, an at-rest edit #889 and the
            # delete prune #3434 all bump it; nothing lowers it), so this read is at or
            # below what the Worker ends up holding. Recording it therefore never
            # overstates the held set — the one thing that would be unsafe, because a
            # later start would then skip a hydrate it needs. A failed read costs only
            # the refresh (the entry stays as it was, so the next start hydrates), so
            # it must not fail the launch.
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
                return hydrate
            # The unpack succeeded, so the Worker's scratch IS the store's working set
            # at (at least) that generation. Record it ONLY now: a failed hydrate
            # leaves a torn tree the Worker's own marker does not claim either.
            #
            # Prefer the generation the Worker DECLARED it served (issue #2500) over the
            # pre-dispatch read above: the declaration is the Worker's own marker write,
            # taken at hydrate completion, so it cannot understate the way the pre-read
            # can — a publish landing between the read and the hydrate's completion
            # leaves it behind. The pre-read stays as a floor for a downlevel Worker
            # that predates the field and so declares nothing; a declared value can
            # only be >= the pre-read, so this is ``max(declared, pre_read)`` in effect.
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
        # Re-read the intent right before the start goes out (issue #3737). A stop
        # takes no exclusion against a launch, so one can commit while this launch
        # hydrates (which can take minutes) or reads the store generation. The
        # Worker answers that stop SERVER_NOT_FOUND, because nothing runs yet, and
        # the stop releases the row; a start sent after it would launch an instance
        # under a stopped, unassigned row that nothing reconciles. The stop intent
        # wins: answer the conflict and send nothing. Nothing is compensated or
        # unassigned here, because the stop owns the placement decrement and the
        # release. A row re-placed on another Worker meanwhile is refused the same
        # way.
        #
        # The re-read cannot see two things (issue #3739): a stop that commits after
        # it, and a stop followed by a newer start on this same Worker, which leaves
        # the row looking exactly as this start left it. The stop-intent count
        # covers both: any write that withdrew this start's intent has bumped it.
        # The compare runs after the re-read's unit of work has closed, and nothing
        # from it to the enqueue in ``control_plane.start`` awaits, so a stop that
        # has not bumped by then is enqueued after this start, and the Worker's
        # per-server lane runs it as a real stop.
        #
        # The same unit of work clears the row's ``awaiting_hydrate`` (issue
        # #3890): the Worker now holds the store's working set, because the hydrate
        # above landed, or its held generation is at least the store's or the base
        # of its own publish of the store's (issue #4005), so its snapshots may
        # publish again. That is true of this start's placement
        # only. A stop may have released the row meanwhile and a newer start
        # placed it on this same Worker, whose hydrate has not landed (r2 review).
        # So the clear runs only once the re-read passes the compare, and its write
        # also asserts the row's ``updated_at`` as that read saw it. A settings
        # edit or a restart moves that stamp too, and one that committed between
        # the read and the write made the clear miss, so the start's own instance
        # was later recorded as an adoption (issue #4800). So the re-read takes
        # the row's lock first and holds it to the commit: such a write waits for
        # this commit, or this read sees it. Only the re-read, the writes below and
        # the commit run under the lock. The compare runs again after the unit of
        # work closes, for the enqueue (above).
        #
        # A hydrate that landed also records the JAR it delivered (issue #3891):
        # the data plane injected the key the row records, so the Worker now
        # holds that ``server.jar``. It is the key the #1676 check in ``__call__``
        # compares with. A skipped hydrate records nothing, because the Worker
        # runs whatever JAR its retained set holds. The write is guarded as the
        # clear is.
        #
        # A read or write that raises (a database error) sends no start either,
        # and each caller handles it as a failure before the send. ``__call__``
        # reverts its intent, as after any such failure (issue #2001); the revert
        # first checks that the intent is still this start's (issue #3741).
        # ``place_and_start`` keeps its assignment: its hydrate succeeded, so once
        # the reconciler's grace lapses, and while this Worker is connected, the
        # reconciler re-sends the start here, without a second hydrate if the
        # store has not moved past the generation recorded above.
        # ``redispatch_start`` reverts nothing, as on any failure.
        async with self.uow:
            await self.uow.servers.lock(server_id)
            current = await self.uow.servers.get_by_id(server_id)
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
        # Source the per-server memory limit from the config blob (#705 helper) and
        # convert MiB -> bytes for the wire (#706). Unset runs under the operator's
        # max (issue #4772); with no max either -> 0, so the Worker driver keeps
        # picking a default heap (pre-#706 behavior). A stored limit above the max
        # runs at the max, and the operator is told (issue #5042).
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
        # Source the per-server CPU allocation from the config blob (#722 helper) and
        # carry it as-is on the wire (#723). Unset -> 0, so the Worker driver applies
        # its default weight. No derivation (unlike the memory -> -Xmx path).
        cpu_millis = cpu_allocation_from_config(server.config) or 0
        # The server.properties seed, from the row's assigned game port and a
        # fresh RCON password (issues #2826, #4769). The Worker applies it before
        # the launch: whole when the working set has none, and as its port and
        # RCON lines over an existing file, so the server binds the row's port
        # and the password rotates. The launch container publishes its ports. A
        # row with no assigned port (#310) has nothing to seed.
        seed = (
            new_server_properties(
                game_port=current.game_port, rcon_password=self.token_generator()
            )
            if current.game_port is not None
            else b""
        )
        # Noted as it is enqueued, for a stop convergence to see (issue #3766).
        self.stop_intents.start_sent(server_id)
        # The Worker may hold a working set again once it runs this start, even
        # one whose launch fails without a report (issue #4312).
        self.nothing_held.forget(server_id)
        outcome = await self.control_plane.start(
            worker_id=worker_id,
            server_id=server_id,
            server_type=server.server_type,
            jar_relpath=_DEFAULT_JAR_RELPATH,
            minecraft_version=server.mc_version,
            memory_limit_bytes=memory_limit_bytes,
            cpu_millis=cpu_millis,
            edits=edits,
            server_properties_seed=seed,
        )
        if skip_hydrate and is_working_set_absent_refusal(outcome):
            # The Worker refused the start because the working set this launch was
            # told to reuse is not on its disk (issue #2499). That refusal is the ONLY
            # evidence anybody has that the held-working-set inventory is wrong: every
            # input to it — the register-time scan, #2477's hydrate-side recording,
            # #2481's publish-side declaration — is honest about the moment it was
            # taken, and none of them re-checks at launch, so an out-of-band
            # destruction of a live Worker's scratch has no floor between two
            # registrations. Replay the launch WITH the hydrate that was skipped: the
            # hydrate rebuilds the working set from the authoritative store AND
            # re-records what the Worker now holds, so the stale entry corrects itself
            # and nothing has to clear it separately.
            #
            # Recursing is bounded at one extra attempt: the replay passes
            # skip_hydrate=False, so its own start cannot meet an absent working set —
            # a hydrate that reports success has created the dir (200 unpacks the tree,
            # 204 still stamps the generation marker, whose write MkdirAll's) — and a
            # refusal on the replay therefore falls through as an ordinary failure.
            #
            # ``dispatch`` is deliberately NOT reset. The refused start was definitely
            # not applied, so resetting it would also be honest, but leaving it set is
            # the conservative half of the #101 tradeoff — and it matters on exactly one
            # path: a ``WorkerUnavailableError`` from the replay's hydrate (a timeout or
            # a lost response) leaves ``__call__`` keeping desired=running and the
            # assignment for the reconciler to retry against the SAME Worker, instead of
            # compensating and letting a re-placement land elsewhere. A replay hydrate
            # that merely returns a FAILED outcome is not covered by it either way:
            # ``__call__`` reads the status, finds neither INVALID_STATE nor BUSY, and
            # compensates regardless of ``attempted``.
            #
            # The skip cleared the row's ``awaiting_hydrate`` on a proof this refusal
            # has just disproved, so the replay owes the hydrate again until it lands
            # (issue #3890): a refused replay must not leave the Worker's scratch
            # publishable.
            #
            # Log it: the condition means a live Worker's scratch was destroyed
            # underneath it, and a self-healing recovery nobody can see is how the next
            # occurrence gets harder to diagnose. This line and the Worker's own WARN
            # are what tell the operator it happened (issue #2499).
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
                edits=edits,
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

        The convergence an ``INVALID_STATE`` start or hydrate outcome is owed
        (#213): the Worker performed no transition, so no ``StatusChange`` will
        come to record it. The write asserts the row is still on ``worker_id``.

        It is stamped ``answered_at``, the instant the API read that answer
        (issue #4117), not when it is made: work done in between, such as
        :meth:`_unmark`'s round trip, could otherwise stamp it after a report
        read since, which it would then overwrite, or after the Worker's
        session ended, whose ``unknown`` it would then outlive. An outcome no
        Worker sent carries no instant and is stamped now.

        ``owe_again`` is passed when the refused step was the hydrate (issue
        #3865): the marks of the files the start regenerated, for a launch that did
        not happen. The instance keeps its own working set, and its snapshots
        publish that set's player files over the store, so the files are owed
        again in this same transaction, as :meth:`_owe_group_files_again` says.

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
        # Keep the return honest (issue #292): reflect the observed state on the
        # entity only when the guarded write landed; if a same-instant/fresher
        # write won the #216 guard, leave the as-read fields rather than claim a
        # write that did not happen.
        if applied:
            server.observe(ObservedState.RUNNING, observed_at)
            # Sync the Bedrock tunnel to match the convergence write (issue
            # #1602): the repository write above bypasses the sink's hook, so
            # without this the tunnel is never opened on the INVALID_STATE path.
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
        """Record observed=unknown for a server kept on ``worker_id`` (issue #3890).

        The Worker refused the hydrate with an answer that does not rule out an
        instance of the server there, or left it unanswered (issue #3923), and the
        start keeps the server on it. The
        observed state the row carries was not reported by this Worker, which
        cannot report on a server no record named, so it says nothing about it.
        ``unknown`` is what the API knows. It also sends both reconciler arms back
        to this Worker: a running intent is retried here (a stale ``running``
        would read converged, and nothing would retry the start that was never
        sent), and a stop whose dispatch fails is sent again rather than released
        under that instance on the strength of a stale ``stopped``. The write
        asserts the row is still on ``worker_id``.

        The write is stamped with the placement's instant, the ``updated_at`` of
        the commit that put the row on ``worker_id``, not with now. The row has
        named that Worker since then, so a report it sent during the hydrate's
        round trip has landed already, and the #216 guard keeps that newer fact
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
        """Owe again the player files a start regenerated for no launch (#3865).

        Run inside the caller's unit of work, for an instance of the server on the
        start's Worker that it adopts (:meth:`_record_running`) or may turn out to
        run (:meth:`_record_unknown`, issue #3890). That instance keeps its own
        working set, and its snapshots publish that set's player files over the
        store. So two sets of files are owed: those of the marks the start read
        (``owe_again``), and every file a group manages, since the launch of another
        instance may have cleared a mark this one never applied. A file no group
        manages is left as the game left it. That includes one whose last group was
        detached or deleted, if the launch of another instance cleared the mark that
        change left: nothing owes it any more, so the instance's copy stays.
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
        """Read the store generation a pending hydrate will serve at least (#2477).

        ``None`` when Storage could not be read: the held-inventory refresh is an
        optimisation over a mirror the Worker's next registration rebuilds anyway, so a
        transient read failure must not turn a working hydrate-then-start into a failed
        start. Skipping the refresh only costs the next start a hydrate it may not have
        needed — the pre-#2477 behaviour.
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

    async def _place(self, server: Server) -> WorkerId:
        """Place ``server`` with commit-based resource awareness (#710).

        Sums the declared resources of the servers already running on each Worker
        (the committed accounting) and passes them, with this server's own memory
        request, through the control-plane seam so placement can avoid grossly
        oversubscribing a host's advertised memory. The DB read lives here at the
        application boundary; the pure placement filter stays free of I/O.

        A pinned server is placed only on its Worker (issue #4096). Raises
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
        )
        if placed is None:
            raise NoEligibleWorkerError(str(server.id.value))
        if isinstance(placed, PinnedWorkerState):
            raise PinnedWorkerUnavailableError(
                str(server.id.value), worker_state=placed
            )
        return placed

    async def _check_eula(self, community_id: CommunityId, server_id: ServerId) -> None:
        """Verify the server reads eula.txt as accepted; raise if missing or unsigned.

        The file is read as the server reads it (:func:`eula_accepted`, #4748).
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
        the upstream build has not changed. A provisioning failure surfaces before
        placement so the start fails cleanly.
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
        """Whether ``server`` still holds the intent of one start (issue #3739).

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

        ``redispatch_start`` marks the row ``awaiting_hydrate`` before its wait
        (issue #4024). When its hydrate was not sent, the Worker refused it
        before the pull, or the Worker said its transfer failed before the swap
        (issue #4041), the Worker's working set is the one the row described
        before the mark, so the row goes back to that. ``marked`` is the row as
        the start read it when its mark changed it.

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

        The desired state and assignment were committed before the dispatch; on
        failure we honestly undo them so the record does not claim a server is
        running when the Worker rejected it.

        Only this start's own intent is reverted (issue #3741). While the start
        hydrated, a stop may have released the row and a newer start placed it
        again, on this Worker or another, and sent its start. Reverting that intent
        would leave the newer instance under a stopped, unassigned row, and the
        placement load wrong: the decrement would drop the newer start's entry on
        this Worker, or leave its entry on another Worker counted for a row that no
        longer runs. So the revert runs only while :meth:`_still_owns` holds: the
        count is still ``stop_intent_count``, the one this start read before its
        intent existed, and the row is still desired=running on this start's
        Worker. Otherwise the newer transition owns the row and its load, and both
        are left alone.

        The check, the write and the load decrement run under the server's
        start-intent lock (``start_intent_lock.py``). The two writes that create a
        start intent (the compare-and-set and commit in ``__call__`` and
        ``place_and_start``) hold it too, from their count read on, so no newer
        intent can land in between, and a newer start reads its count only after
        this revert's bump and confirms its load only after this revert's
        decrement. A drain holds it too, from before its compare-and-sets through
        its bumps and decrements (issue #3854). A stop takes no such lock, but it
        only withdraws: one that lands in between moves the row out of running,
        and the compare-and-set below then matches nothing. The revert does not
        take the lifecycle lock. Operations that cannot create an intent hold
        that one across Storage I/O (a backup upload or delete, a prune, the
        integrity sweep), and a revert waiting behind one would give up busy and
        leave the row running with no start sent. A count that has already moved
        skips the revert without taking any lock: nothing of this start's is left
        to undo.

        Placement-load decrement semantics (symmetric with StartServer's
        increment): decrement **iff** the revert compare-and-set actually
        reverted the row (rowcount true). If the CAS matched no row, a concurrent
        transition (e.g. a stop) already moved the state out of running, or the
        row off this start's Worker (issue #3792), and owns the decrement;
        decrementing here too would drive the count below the true running
        tally. If the compensation commit itself errors the DB state is
        unknown, so we do **not** decrement and log loudly — the reconnect
        assignment rebuild reconciles the count from the authoritative tally. It
        still bumps, as a stop does (issue #3739): the commit may have landed.
        Once the commit has returned, the row is released and the decrement
        stands, even if the unit of work's exit (its rollback and close) then
        raises or is cancelled: the decrement runs before that exit, as the
        start's own confirmation does (#840).

        If the compensation itself fails, the original dispatch failure
        (``original``) must not be masked: we log both errors explicitly and
        re-raise the compensation error chained from the original so neither is
        lost (the record is left diverged, which a reconciler later detects).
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
                    # Withdrawn, so it bumps like a stop (issue #3739): a re-sent
                    # start of this same intent that has not sent yet sees it. The
                    # revert sends no stop, so one already sent is not caught. It
                    # bumps when the commit raises too, as a stop does: the commit
                    # may have landed.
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
        which proves a live instance, nor one whose refusal leaves an instance
        possible, issue #3890, nor one left unanswered, issue #3923): no start
        ever reached a Worker, so
        clearing the assignment to let a later tick re-place elsewhere cannot
        double-start (issue #101's stickiness invariant). A post-dispatch failure
        does NOT call this — the assignment must stick for a same-Worker redispatch.

        Unlike :meth:`_compensate`, the desired state is **left running**: the
        running intent is authoritative and was not created by this reconcile path,
        so a dispatch failure must not silently flip it to stopped — it only means
        the freshly-chosen Worker did not take the launch. We clear the assignment
        (and decrement its load iff the revert matched) so a later tick re-places on
        a fresh Worker.

        Only this placement's own assignment is undone, under the start-intent
        lock and not the lifecycle lock, by the same rule as :meth:`_compensate`
        (issue #3741). A stop and a newer start on this same Worker leave the row
        looking as this placement left it, and clearing that start's assignment
        would let a later tick place a second instance elsewhere while the first
        runs.

        A failed unassign-commit is benign: it is logged (not masked) and the row is
        left assigned + desired=running, so the next tick sees an assigned orphan and
        takes the ``redispatch_start`` path to the SAME Worker — exactly the
        post-dispatch behavior, which is safe. We do not decrement the load in that
        case (the DB state is unknown; the reconnect rebuild reconciles it). Once
        the commit has returned, the decrement stands even if the unit of work's
        exit then fails, as in :meth:`_compensate`.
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
                    # commit raises, with the same limit (issue #3739).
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

    Graceful by default; ``force`` skips the Worker's graceful (RCON) path and
    takes the immediate-kill path (issue #270). The rest of the flow — desired
    flip, placement-load decrement, final snapshot, unassign — is identical.

    No compensation on a failed dispatch (issue #2435). Unlike a start, there is
    no stop failure class where the API can establish that the stop did not and
    will not take effect: ``BUSY`` leaves the outcome unknown (the in-flight
    command is typically a detached stop still confirming termination, which
    usually succeeds), ``INTERNAL`` can leave an orphan that terminates moments
    later, and a timeout/disconnect may already have been applied
    (``SERVER_NOT_FOUND`` is the success path below, not a failure). So
    ``desired_state=stopped`` stands and the reconciler's ``redispatch_stop``
    owns convergence. Reverting it to ``desired=running`` would do active harm:
    the row would match the reconciler's start rule as soon as ``observed``
    became stopped/crashed/unknown — the expected evolution of the two commonest
    failed stops — and resurrect the server the operator asked to stop. The
    placement decrement above cannot be undone either
    (``increment_assignment`` only confirms an existing reservation), so a revert
    would additionally undercount the Worker's load until the next reconnect
    rebuild.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    clock: Clock
    # Where a failed final snapshot waits for the Worker's uploads of the server
    # that the data plane still commits (issue #4004). Required, so no site can
    # release over such an upload by leaving it out.
    store_generation: StoreGenerationReader
    bedrock_tunnel_sync: BedrockTunnelSync = NullBedrockTunnelSync()
    # Where a settled stop refusal is recorded for the reconciler to read (issue
    # #2478): it is the only thing that tells a stop the Worker REFUSED apart from
    # one that may never have been sent, which decides whether the replay waits the
    # full grace or a short one. Defaulted to a private instance so the many call
    # sites that never reach the reconciler need not wire it; an unwired site simply
    # records into a journal nobody reads, and the replay keeps the full grace.
    stop_refusals: StopDispatchRefusals = field(default_factory=StopDispatchRefusals)
    # Where a finished stop whose write failed is recorded for the reconciler to read
    # (issue #3441), so its replay waits the short grace rather than the full one.
    # Defaulted for the same reason as ``stop_refusals``.
    unrecorded_stops: UnrecordedStops = field(default_factory=UnrecordedStops)
    # Where a write of a final-snapshot refusal whose COMMIT failed is recorded
    # (issue #4152), so the next refused attempt of the server, in time or late,
    # announces the refusal. Process-wide in production, shared with every
    # ReleaseHeldServer, whose release forgets it; defaulted for the same reason
    # as ``stop_refusals``.
    unannounced_refusals: UnannouncedRefusals = field(
        default_factory=UnannouncedRefusals
    )
    # How many final snapshots in a row of a hold met a session end (issue #4007,
    # ``final_snapshot_session_ends.py``). Process-wide in production, since the
    # reconciler builds a StopServer per retry; defaulted for the same reason as
    # ``stop_refusals``, and kept so by the late-snapshot sink, which takes no
    # final snapshot.
    final_snapshot_session_ends: FinalSnapshotSessionEnds = field(
        default_factory=FinalSnapshotSessionEnds
    )
    # The per-server exclusion every snapshot-then-release flow holds (issue #3491,
    # ``stop_convergence.py``). Process-wide in production — every construction
    # site wires the one app-state instance; the private default only serves the
    # call sites (unit tests) that never run two flows at once.
    stop_convergence: StopConvergenceGuard = field(default_factory=StopConvergenceGuard)
    # Bumped when this stop withdraws a start intent (issue #3739,
    # ``stop_intents.py``), and by a stop convergence before it sends or releases;
    # that convergence also reads from it whether a start sent here may still be
    # launching (issue #3766). Process-wide in production, shared with every
    # StartServer; the private default only serves the call sites that never race
    # a start, the late-snapshot sink among them (its release withdraws nothing).
    stop_intents: StopIntentCounter = field(default_factory=StopIntentCounter)
    # Which Worker holds nothing for each server (issue #4312, ``nothing_held.py``):
    # a stale-stop release with the Worker gone records no failure while it names
    # the row's Worker and last report. Process-wide in production, shared with
    # the snapshot scheduler and every StartServer; the private default records
    # the failure as before, as does the late-snapshot sink's, which never reads it.
    nothing_held: NothingHeld = field(default_factory=NothingHeld)
    # When this process's control-plane listener started, and the reconciler's
    # ``grace_seconds`` (issue #3966). Until a grace has passed since the start,
    # a Worker that has not registered with this process may only not have yet,
    # so an operator stop does not release its server without the final
    # snapshot. ``None`` (no listener, and the sites that never take an
    # operator's second stop) releases at once.
    listener_started_at: dt.datetime | None = None
    grace_seconds: int = 0

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId, force: bool = False
    ) -> Server:
        # A server of another community is not found before the claim (issue
        # #4077): the claim's 409 would say that it exists and is converging.
        async with self.uow:
            await _load(self.uow, community_id, server_id)
        # Held from before the desired flip to the release, so a stop that finds
        # another stop convergence in flight for the server refuses (409) without
        # flipping, dispatching or releasing anything (issue #3491).
        with self.stop_convergence.claim(server_id):
            return await self._stop(
                community_id=community_id, server_id=server_id, force=force
            )

    @contextmanager
    def _recording_unwritten_stop(
        self, server_id: ServerId, *, answered_at: dt.datetime | None
    ) -> Iterator[None]:
        """Record a finished stop whose write raises, then re-raise (issue #3441).

        Without the record the row, left diverged and assigned, looks like a stop
        that may never have been sent, and the reconciler waits the full grace. Wrap
        only a write made while nothing is in flight for the server: the Worker has
        answered the stop or reported the process gone, and no final snapshot of it
        can still be uploading.

        The record carries ``answered_at``, the instant the API read the Worker's
        answer the write follows (issue #4117), as the observed state converged
        from that answer is stamped. A report read after the answer is then newer
        than the record, and one read before it is not, however long the answer
        waited to be handled. A write that follows no Worker's answer is recorded
        at the instant it began, not the one it raised at (issue #3981). Either
        way, a Worker that drops after that instant, while the answer waits to
        be handled or while the write fails, is newer than the record, which no
        longer keeps the short grace: the Worker may be back with a working set
        no final snapshot has taken.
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
            server = await _load(self.uow, community_id, server_id)
            if server.desired_state is DesiredState.STOPPED:
                # Already a stop intent (issue #3491): the convergence the
                # reconciler runs for this row once its grace lapses, run now.
                owed = stopped_intent_action(server, self.control_plane)
                if owed is None:
                    raise InvalidLifecycleTransitionError(str(server_id.value))
                # The Worker as this stop found it, read with the selection: one
                # that drops before the convergence reads the row again keeps the
                # row, as on the reconciler's path (issue #3963).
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
                    # Held by a refused final snapshot (issue #4111): the stale-stop
                    # arm would release it without the snapshot it is held for. Only
                    # the Worker's return, the disconnected-Worker grace (PM ruling
                    # 2(a) on #3697) or ``ReleaseHeldServer`` releases it. A row
                    # with no refusal recorded is released at once, as before, once
                    # no upload of it from that Worker is in flight (issue #4483)
                    # and the Worker has had its chance to re-register (below):
                    # the manual move off a Worker that never returns
                    # (CONFIGURATION.md Section 5.6).
                    raise HeldServerWorkerNotConnectedError(str(owed_worker.value))
                if (
                    owed_worker is not None
                    and not owed_on_connected_worker
                    and self.listener_started_at is not None
                    and self.control_plane.worker_offline_since(worker_id=owed_worker)
                    is None
                ):
                    # A Worker this process has never seen (issue #3966): within a
                    # grace of the listener's start it may only not have registered
                    # yet, and may come back with the instance alive. A release now
                    # would take neither a stop nor a final snapshot, so the stop
                    # leaves the row assigned, as the reconciler does (#3916).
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
                # reconciler retries its placement (issue #3815). The stop withdraws
                # it all the same; only the dispatch below has nobody to go to.
                worker_id = server.assigned_worker_id
                applied = await _mark_stopped(self.uow, server, at=self.clock.now())
                if not applied:
                    # A concurrent transition already moved the row out of running,
                    # off the Worker it was read on (issue #3792), or onto one: a
                    # placement of an unassigned row (issue #3815). Abort before
                    # dispatch or the placement-load decrement so the lost race
                    # does not double-decrement the count (FR-SRV-2).
                    raise LifecycleTransitionConflictError(str(server_id.value))
                # Withdrawn: bump as the commit returns, before anything else can
                # await (issue #3739). A start of this intent that has not sent yet
                # sees it; one that has is ahead of the stop sent below. Bump when
                # the commit raises too: it may have landed, and then no stop is
                # sent at all. The cost: a commit that truly failed refuses an
                # in-flight start of the still-running intent, which then waits for
                # the reconciler's re-send.
                # The bump records the stamp the flip wrote (issue #4024, see
                # ``StartServer._unmark``).
                try:
                    await self.uow.commit()
                finally:
                    self.stop_intents.bump(server_id, flipped_at=server.updated_at)
                # Decrement the placement load symmetrically with StartServer's
                # increment, right after desired flips to stopped. This keeps the
                # in-memory count consistent with the authoritative running-server
                # tally (running_assignment_ids_for_worker, used to rebuild after a
                # reconnect): both define load as "servers assigned with
                # desired=running". Deferring the decrement to the
                # StatusChange(stopped) event was considered but would leave the
                # count disagreeing with the desired-state tally during the
                # graceful-stop window and on a missed event.
                # As the commit returns, with no await in between, and before the
                # unit of work's exit (#840): an exit that raises or is cancelled
                # after the flip committed would otherwise skip it, and the entry
                # would stay counted until a reconnect rebuild (issue #3849). A
                # commit that raises skips it: the flip may not have landed, and
                # the rebuild reconciles the count, as after a revert's (see
                # ``StartServer._compensate``).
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
            # The Worker ran it, behind any start sent before it (issue #3766).
            self.stop_intents.stop_ran(server_id)
        if outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # The Worker has no live instance to stop (e.g. the process crashed on
            # the EULA, issue #197): stopping a not-running server is a no-op, not a
            # failure. The Worker's handleStop returns SERVER_NOT_FOUND (no live
            # instance on this Worker), never INVALID_STATE, for this case
            # (worker/internal/application/instancemanager/instancemanager.go,
            # handleStop, its takeNotFound arm).
            # The stop intent already landed (desired=stopped committed above), so
            # this is the RELEASE half of the stop path — identical to the one the
            # reconciler's crashed arm runs (issue #2448); see
            # ``_release_after_final_snapshot``. A release kept for a session end
            # still answers the stop, as on a snapshot timeout (issue #3981), and
            # so does one kept for a refused final snapshot (issue #3697).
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
            # refused-stop grace instead of the 660s the possibly-unsent case needs
            # (issue #2478). Without this the server the operator asked to stop keeps
            # running — and accepting players — for 11-12 minutes after a refusal the
            # system already knows about (issue #2442).
            # Recorded as the answer was read (issue #4117), so a report read
            # after it supersedes the refusal, however long the answer waited.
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
                # The Worker tracks no instance and could not end a container of
                # the server it left (issue #3923), which is why it would refuse
                # the final snapshot UNAVAILABLE too. A row that reads unknown is
                # sent the stop again, never that snapshot, so the stop records
                # the refusal, and the operator may release the server without
                # the snapshot (issue #4596).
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
        # the assignment (issue #847). Recording observed=stopped here is safe — a
        # subsequent late StatusChange(stopped) from the Worker writes the same
        # stopped state while the final snapshot holds the assignment, and once the
        # clear releases it, is dropped by the sink's ownership guard
        # (``ServersServerStateSink.record_observed_state``, "dropping status report
        # from non-owning worker"). Either is acceptable, since this write already
        # converged the cache. The stop is done, so a release kept because the final
        # snapshot met a session end still answers with the server stopped and
        # assigned, as on a snapshot timeout (issue #3981), and so does one kept
        # because the Worker refused the snapshot (issue #3697).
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
        """Converge observed=stopped, snapshot, then DELAY the unassign (issue #847).

        Shared by ``__call__`` and ``redispatch_stop`` so BOTH confirmed-stop call
        sites take the identical sequence. The ordering closes the stop→re-place
        generation race: the unassign is held until the final snapshot SETTLES, so a
        start that races the in-flight snapshot finds the assignment still set and
        its unassigned-only compare-and-set 409s — it cannot re-place the
        server on a DIFFERENT worker whose hydrate would pull store generation N
        while the final (would-be N+1) snapshot is still uploading.

        The unassign cannot wait on the later StatusChange(stopped) event: a start
        blocked on the unassigned-only CAS must be unblocked the moment the snapshot
        settles (issue #206). The clear-vs-HOLD decision keys on whether the
        worker's upload is still live, which splits the ``WorkerUnavailableError``
        the dispatch may raise by its underlying cause (issue #847):

        * SESSION END (``not_connected``, ``upload_may_be_live`` False — the worker
          session ended before or while the snapshot ran, or a fast reconnect retired
          it, so its ``serveCtx`` cancelled the transfer worker-side and the Worker
          sends nothing more of it, though the data plane may still commit a body of it
          that it holds, which a later release of the row waits for unless the
          snapshot it takes publishes or finds no working set (issues #4004,
          #4483)): the clear is SKIPPED too, and ``_final_snapshot`` raises (issue
          #3981). The Worker may still hold the working set and be back seconds later.
          Releasing would orphan that set in its retained scratch (#845) while a start
          placed the server from the older store. The reconciler's stale-stop arm takes
          the snapshot once the Worker is back, or releases the row a grace after the
          drop. A stop sent by ``__call__`` still answers, with the server stopped and
          assigned; ``redispatch_stop`` raises, so the reconciler counts the failed
          attempt.
        * TIMEOUT (``upload_may_be_live`` True — the worker session is healthy and
          the API deadline only abandoned the pending future; the proto has no
          command-cancel, so the worker uploads to completion and may publish late):
          the clear is SKIPPED, symmetric with the cancellation case below. Clearing
          here would release the row while the upload is still in flight, letting a
          racing start re-place on a DIFFERENT worker and reopening the very
          stop->re-place race this method exists to close. Holding is strictly
          better: with ``grace_seconds > snapshot_timeout_seconds`` (enforced by the
          app.py floor warning), an upload that finishes in the snapshot-budget..grace
          margin lands while the row is STILL HELD (base == current, assignment
          intact) → the late publish succeeds, then the stale-stop arm clears and the
          next start hydrates the captured generation; the race never opens.
        * FAILED while the data plane still commits its upload (issue #4004,
          ``upload_may_be_live`` True): the clear is SKIPPED, as on a timeout.
          ``_final_snapshot`` waits for that upload out of the snapshot budget
          first, so this is a commit that outlasted it. The Worker has answered,
          so no late result follows: the stale-stop arm takes the snapshot again.
        * REFUSED ``BUSY`` or ``UNAVAILABLE`` (issue #3697): the clear is SKIPPED,
          and ``_final_snapshot`` raises :class:`FinalSnapshotRefusedError`. The
          Worker packed nothing and still holds the working set the snapshot owes,
          so releasing would lose it to a start elsewhere or an at-rest write. The
          row records the refusal and the reconciler's stale-stop arm retries the
          snapshot. As on a session end, ``__call__`` still answers and
          ``redispatch_stop`` raises.

        On CANCELLATION of the task at the snapshot await (by whatever cancels it: a
        client disconnect does not, on the shipped server stack, issue #3950) the
        clear is likewise SKIPPED — the dispatched snapshot keeps
        uploading worker-side (abandoning the pending future signals nothing to the
        worker, and the proto has no command-cancel), so holding the assignment is
        CORRECT for the same reason as the timeout case. The ``CancelledError``
        propagates past the clear, leaving the row at (stopped, stopped, assigned).

        In both held cases the dispatch discarded its pending future, so the
        worker's late ``CommandResult`` — once the upload settles — releases the
        hold via the late-snapshot sink (#891/#901), except a failure that finds an
        upload of the server from that Worker still in flight on the data plane,
        which releases nothing (issue #4004); the reconciler's stale-stop arm
        (``clear_stale_assignment``) is the backstop, recovering the row once the
        grace window lapses if no late result releases it — grace-bounded.
        """

        # Stamped as the Worker's answer was read, as ``_record_running`` is (issue
        # #4117).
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
        # Keep the return honest (issue #292): mutate the entity only when the write
        # landed; if the #216 guard dropped it, leave the observed fields as-read.
        if applied:
            server.observe(ObservedState.STOPPED, observed_at)
            # Close the Bedrock tunnel (issue #1602).
            await self.bedrock_tunnel_sync.sync_observed(
                server_id=server_id,
                worker_id=worker_id,
                bedrock_port=server.bedrock_port,
                running=False,
            )
        # Final snapshot AFTER the process has exited (the confirmed stop returns only
        # once the Worker reports the process gone) and BEFORE the unassign, so the
        # captured working set is quiescent (FR-DATA-4, FR-DATA-7).
        #
        # ``_final_snapshot`` returns normally on success, on a failed snapshot, and
        # on a dispatch TIMEOUT (``WorkerUnavailableError`` is caught and logged
        # inside it), reporting ``upload_may_be_live`` for the timeout, and for a
        # failure whose upload the data plane still commits (issue #4004). The clear
        # runs for success and any other failure — nothing of the upload is in
        # flight, so releasing the assignment is correct — but is SKIPPED on those
        # two, because the upload may still publish; holding the row lets the
        # stale-stop arm recover it
        # (issue #847), the same as the cancellation path, which propagates OUT of
        # ``_final_snapshot`` and skips the clear too. So does a session end, which
        # ``_final_snapshot`` re-raises (issue #3981), and a refusal that keeps the
        # Worker, which it raises (issue #3697). The clear is
        # independently CAS-guarded (``clear_assignment_after_final_snapshot`` matches
        # only a still desired=stopped row still assigned to this worker), so it is run
        # regardless of ``applied``: even if the #216 guard dropped the observed write,
        # post-#847 no other path unassigns (the sink no longer does), so running the
        # clear cannot clobber a fresher write and removes the wedge the old
        # ``applied`` gate left for the full grace window.
        snapshot = await self._final_snapshot(server=server, worker_id=worker_id)
        # Unlike ``_release_after_final_snapshot``, this clear is NOT gated on the
        # convergence having landed (``at_rest_under_us``); it is the only unconditional
        # clear in the file, and by design. The clear's CAS (issue #847) matches only on
        # desired=stopped + assigned-to-us — it does not screen ``observed`` — so on a
        # dropped convergence (#216 freshest-wins) the clear would still fire, and if
        # the winning row read ``running`` it would strand (stopped, running,
        # unassigned): not ``is_at_rest()`` and skipped by ``_action_for`` when
        # unassigned, the permanent wedge of the #2439/#2452/#2467 class. What rules
        # that out here is the CONFIRMED stop: the Worker just reported a terminal
        # ``stopped`` that cannot be overtaken by an earlier ``running``. Note it is
        # FIFO/sequential ordering, not coalescing, that carries this: the #96
        # latest-state-wins only supersedes a still-pending event under backpressure
        # (the per-server pending slot), and a fast-path ``running`` already in the
        # buffered ``events`` channel is not replaced. The Worker instead has a single
        # sender per stream, so ``stopped`` follows the ``running`` it trailed in that
        # FIFO channel. That it precedes the final snapshot's ``CommandResult`` rests
        # on timing, not on order: the sender selects across the events and results
        # channels (worker/internal/domain/session/session.go), and a ``stopped``
        # held in the per-server pending slot waits for the channel to drain. The
        # Worker queues ``stopped`` before it answers the stop, and the snapshot is
        # dispatched only once the API has read that answer, so ``stopped`` has a
        # round trip and the snapshot's run to be sent first. Read first, it is
        # committed by the API's strictly sequential ``_process_inbound``
        # (fleet/adapters/grpc_server.py) before ``_final_snapshot`` resolves and
        # this clear fires. The convergence write then lands before the clear, and no
        # backlogged ``running`` can win the freshness compare after it. The
        # SERVER_NOT_FOUND paths cannot rely on this: they run precisely BECAUSE the
        # crash event was lost, so no replacing terminal report is in flight and a
        # backlogged ``running`` can still sink and win — hence they gate (this
        # asymmetry became load-bearing once #2448 moved the unassign out of the
        # ``record_observed_state`` UPDATE, so a dropped write no longer drops the
        # unassign with it).
        if not snapshot.upload_may_be_live:
            # Shielded through the guard (issue #3491), so a cancelled caller's
            # release keeps the server in flight until it lands.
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
        """Release a stop the Worker answered ``SERVER_NOT_FOUND`` (issue #2448).

        Shared by ``__call__`` and ``redispatch_stop`` so the two paths that release
        a server the Worker holds no instance for cannot drift apart again: before
        this they disagreed with each other AND with ``clear_stale_assignment`` on
        both halves — whether a final snapshot is owed, and what ``observed`` is left
        at. ``SERVER_NOT_FOUND`` is precisely what a Worker answers for a CRASHED
        instance (``pump`` drops it from the instance map via ``forgetIf``), so this
        is the ordinary answer when an operator stops an already-crashed server, and
        the reconciler's crashed arm was already snapshotting that same world.

        **The snapshot is owed.** The Worker's retained scratch still holds the
        crash-window working set — it is GC'd only after a final snapshot PUBLISHES
        (#845) — and a crashed id takes the Worker's at-rest snapshot branch, which
        needs no RCON quiesce and no settle budget. Releasing without it discarded
        everything since the last periodic snapshot. The in-request cost is the one
        this route already pays: a successful graceful stop runs the very same
        pack-and-upload inline (``_record_stopped_then_final_snapshot``), which is
        what ``snapshot_timeout_seconds`` (600 s) exists to span.

        **``observed`` is preserved only for ``crashed``.** The crash is the truth
        about why the server is down and what the operator sees (the shape
        ``(stopped, crashed, unassigned)`` is at rest, startable, and claimed by no
        reconciler arm). Everything else converges to ``stopped``, as before, and
        that narrowness is load-bearing: a lost crash event leaves the row reading
        ``running`` when this answer arrives, and preserving THAT would leave
        ``(stopped, running, unassigned)`` — not ``is_at_rest()`` and matched by no
        reconciler arm, i.e. a permanent wedge of the #2439/#2452 kind. The decision
        is taken from a read INSIDE the write transaction (the crash may have landed
        while the stop was in flight) and carries the same ownership assertion the
        convergence write does (issue #1779), so a row a racing start re-placed is
        left alone by both arms.

        Ordering is the graceful path's (issue #847): snapshot BEFORE the guarded
        clear, so a start racing the in-flight upload finds the assignment still set
        and its unassigned-only compare-and-set 409s instead of re-placing on
        a different Worker mid-upload. A snapshot TIMEOUT therefore HOLDS the
        assignment (``upload_may_be_live``), released early by the worker's late
        ``CommandResult`` (``clear_assignment_after_late_snapshot``, #891) or by the
        stale-stop arm once grace lapses. So does a snapshot that fails because the
        Worker's session ended, which ``_final_snapshot`` re-raises (issue #3981):
        the Worker may be back with the working set, and the stale-stop arm takes
        the snapshot then, or releases the row a grace after the drop. So does a
        snapshot the Worker refuses ``BUSY`` or ``UNAVAILABLE``, which it raises
        too (issue #3697): the row records the refusal and the stale-stop arm
        retries the snapshot. So does a snapshot that FAILED while the data plane
        still commits its upload (``upload_may_be_live``, issue #4004). Any other
        snapshot FAILURE still releases: the server is down and the operator's stop
        succeeded; ``_final_snapshot`` logs publication as unconfirmed and names the
        cross-worker exposure, and the release records it on the row (issue #3977).

        The release is additionally gated on this call having established the row is
        at rest — see ``at_rest_under_us`` below. That is the one place this path
        deliberately does NOT copy the confirmed-stop path, which runs its clear
        unconditionally: there the dropped-write case can only have been beaten by a
        report of a process the Worker just confirmed dead, while here it can be a
        lost-crash-event ``running``.
        """

        # ``at_rest_under_us``: whether this call established that the row reads an
        # at-rest observed state under OUR worker — it converged observed=stopped, or
        # it deliberately left an already-at-rest ``crashed``. It gates the release,
        # which is where this path deliberately differs from the confirmed-stop one
        # (see the docstring): a dropped convergence write (the #216 guard — a
        # same-instant or fresher report won) leaves ``observed`` at whatever that
        # report said, and releasing then could strand (stopped, running,
        # unassigned) — not ``is_at_rest()`` and matched by no reconciler arm, the
        # permanent wedge shape of #2439/#2452. Holding costs a grace window and
        # nothing else: every held triple IS reconcilable, and the arm it lands on
        # re-runs this release.
        # Stamped as the Worker's answer was read, as ``_record_running`` is (issue
        # #4117).
        observed_at = self.clock.now() if answered_at is None else answered_at
        # The Worker answered that no instance remains, and no final snapshot has been
        # dispatched yet, so nothing is in flight if this write fails (issue #3441).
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
                    # onto the returned entity so the response is honest about a crash
                    # that landed after this stop loaded the server (issue #292).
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
                        # The unassign is DEFERRED to after the snapshot (#847), unlike
                        # the pre-#2448 arm which cleared in this same write.
                        unassign=False,
                        expected_worker=worker_id,
                    )
                    at_rest_under_us = applied
                await self.uow.commit()
        # Keep the return honest (issue #292): mutate the entity only when the write
        # landed; if the #216 guard or the ownership assertion dropped it, leave the
        # observed fields as-read.
        if applied:
            server.observe(ObservedState.STOPPED, observed_at)
        if at_rest_under_us:
            # Close the Bedrock tunnel (issue #1602) on both arms — the process is
            # gone either way, and the call is idempotent. The gate also carries the
            # ownership condition both arms take, so a row a racing start re-placed
            # (issue #1779) does not have the NEW placement's tunnel torn down.
            await self.bedrock_tunnel_sync.sync_observed(
                server_id=server_id,
                worker_id=worker_id,
                bedrock_port=server.bedrock_port,
                running=False,
            )
        snapshot = await self._final_snapshot(server=server, worker_id=worker_id)
        if at_rest_under_us and not snapshot.upload_may_be_live:
            # Shielded through the guard (issue #3491), so a cancelled caller's
            # release keeps the server in flight until it lands.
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
        """Release the assignment held across the final snapshot (issue #847).

        Guarded so it only clears OUR still-held assignment: a start cannot have
        re-placed during the window (its unassigned-only CAS saw the held
        assignment), so the guard normally matches; it makes the clear a no-op rather
        than a clobber if the row moved by any other path. What became of the
        snapshot is recorded with the release (issue #3977).
        """

        # The final snapshot has settled, so nothing is in flight if this write fails
        # (issue #3441).
        with self._recording_unwritten_stop(
            server_id, answered_at=snapshot.answered_at
        ):
            async with self.uow:
                cleared = await self.uow.servers.clear_assignment_after_final_snapshot(
                    server_id, worker_id
                )
                if cleared:
                    await _record_final_snapshot(self.uow, server, snapshot)
                await self.uow.commit()
        if cleared:
            _reflect_release(server, snapshot)
            self.unannounced_refusals.forget(server_id)

    async def _final_snapshot(
        self, *, server: Server, worker_id: WorkerId
    ) -> _FinalSnapshot:
        """Capture the working set of a server whose process is gone.

        Shared by ``__call__`` and ``redispatch_stop`` (issue #846) so reconciler-
        and drain-driven stops take the same final snapshot as a direct
        ``server:stop`` — otherwise post-#845 the Worker retains the stop scratch
        waiting on a snapshot that never comes, and progression since the last
        periodic snapshot is lost (FR-DATA-7). Since #2439/#2446 it also serves the
        release of a CRASHED server (``clear_stale_assignment``), and since #2448
        every ``SERVER_NOT_FOUND`` release too (``_release_after_final_snapshot``),
        so the log lines below deliberately do not say "graceful stop": the set is at
        rest on all of them, whether the process exited on command or died.

        A snapshot failure is logged, not raised: the stop itself already succeeded
        and the server is down. A session end and a refusal that keeps the Worker
        are the exceptions, below. The failure is logged at ERROR, not warning
        (issue #841): this is the ONLY final-snapshot path for a graceful stop, and
        the server is now stopped (and about to be unassigned), so there is no
        periodic-snapshot or reconciler retry. A failed result carries no publication
        receipt, so publication is unconfirmed; a later cross-worker re-placement may
        lose progression since the last periodic snapshot (#845/#847). An operator
        can inspect authoritative Storage's current snapshot before recovery (see
        CONTROL_PLANE.md Section 5.1). A silent warning is exactly what hid the #841
        regression (a worker-side empty_snapshot 400 swallowed here), so it must be
        loud. The ONE exception is the Worker's working_set_absent refusal (issue
        #1713): it means the Worker holds no working set for the id at all, which is
        never data this dispatch could have saved — it logs at INFO instead (issue
        #1790). (The Worker self-addresses no Storage; the API drives the snapshot
        because only it knows the (community, server) scope.)

        Returns what became of it. ``upload_may_be_live`` (issue #847) is ``True``
        when the snapshot dispatch TIMED OUT — the worker session is healthy and
        the transfer is still uploading, so the caller must HOLD the assignment
        rather than release it while the upload is in flight. It is ``True`` too
        for a failed snapshot whose upload the data plane still commits once the
        rest of the snapshot budget has run out (``_unless_upload_in_flight``,
        issue #4004). It is ``False`` for success and for any other failed
        snapshot, including one the API could not send at all (no data-plane URL),
        which says nothing about the Worker — clearing is safe. With it comes the
        instant the API read the snapshot's answer (issue #4117), for the caller's
        release to record if its write fails, and whether
        the snapshot published or how it failed, for that release to write on the
        row (issue #3977). A failed one is on the row with its release or not at
        all: if the release fails, the row stays held, and the snapshot is taken
        again.

        A Worker whose session ended re-raises the ``WorkerUnavailableError``
        (``not_connected``) instead: at dispatch, in flight, or retired by a fast
        reconnect that left the Worker connected on a new session (issues #3963, #3981).
        The Worker sends nothing more of it, though the data plane may still commit a
        body of it that it holds, and the Worker may still hold the working set and be
        back within the disconnected-Worker grace, so every caller keeps the assignment
        for the reconciler's stale-stop arm. It takes the snapshot once the Worker is
        back, or releases the row a grace after the drop. Releasing here would orphan
        the set in the Worker's scratch while a start placed the server from the older
        store. A Worker the reconnect left connected, with no drop instant, sends
        nothing more of the snapshot, so the stop is also recorded for the reconciler
        (``unrecorded_stops``), which retries on the short grace (issue #4007). The
        reconnect's registration marked the row ``unknown`` before it retired the
        snapshot (issue #4463), unless the row reads ``crashed``, so the retry sends
        the stop again and takes the snapshot on its ``SERVER_NOT_FOUND`` answer; a
        ``crashed`` row gets the snapshot again. A snapshot that fails waits for any
        upload of it the data plane still commits (``_unless_upload_in_flight``). A
        drop the API saw is never recorded: that Worker may be back with the working
        set, and its row waits a full grace from the drop.

        The hold has no bound (#3701), so a Worker that comes back but loses its
        session at every final snapshot would keep the row held with only logs to
        say so. The session ends in a row of one hold are counted
        (``final_snapshot_session_ends``), and any other end of the snapshot
        forgets the count. At ``_SESSION_ENDS_RECORDED_AT`` the row records it
        (``final_snapshot_failure`` = ``session_ended``, issue #4007), once per
        hold, and stays held. Its release replaces or clears that record.

        A snapshot the Worker refuses ``BUSY`` or ``UNAVAILABLE``
        (``_FINAL_SNAPSHOT_REFUSALS_KEEPING_THE_WORKER``) raises
        :class:`FinalSnapshotRefusedError` instead, after one WARNING and no ERROR
        (issue #3697, the owner decision on #3701). The Worker still holds the
        working set this snapshot owes, so every caller keeps the assignment, and
        the row records the refusal (``final_snapshot_refusal``). The refusal is
        also recorded for the reconciler (``unrecorded_stops``), once it is
        answered: nothing of the snapshot is in flight, so the stale-stop arm
        retries it on the short grace, with no bound. Only a snapshot that
        settles otherwise, or an operator's release without it
        (``ReleaseHeldServer``), releases the row.

        Only a release clears the recorded refusal, with the assignment. A retry
        left unanswered (a timeout or a session end) keeps the row and the refusal
        alike (issue #4111): the snapshot the row is held for is still owed, and
        a stop while its Worker is gone must not mistake the row for one never
        refused. A later refusal rewrites it. It is written only from here,
        from the late result of a final snapshot, from a stop refused over a
        leftover (issue #4596) and, when that write failed, from the next stop
        sent (issue #4643), all under the stop-convergence claim, so the value
        this reads before the dispatch is still the row's when it answers.

        A row whose Worker is not known to hold the store's working set
        (``awaiting_hydrate``: it has not hydrated the server under this assignment,
        issue #3890, or a re-sent start marked it for a new hydrate that has not
        cleared the mark, issue #4024) is not snapshotted at all, and this returns
        an outcome with nothing set, so the caller releases it. That Worker's scratch
        may be a leftover older than the store, and publishing it would replace the
        newer working set. The store wins, as it did when a refused hydrate gave the
        Worker back, and the next start's hydrate displaces the scratch. The row is
        read here, so all three callers pass this one check.
        """

        server_id = server.id
        # A dispatched snapshot may outlive its caller, so a finished stop recorded
        # before it no longer means nothing is in flight (issue #3441). A recorded
        # stop refusal goes for the same reason: it no longer describes the latest
        # attempt (issue #3682).
        self.unrecorded_stops.forget(server_id)
        self.stop_refusals.forget(server_id)
        async with self.uow:
            current = await self.uow.servers.get_by_id(server_id)
        recorded = None if current is None else current.final_snapshot_refusal
        # The hold this snapshot settles: for a held retry of its late result
        # (issue #4081), and for the count of its session ends (issue #4007).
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
                # Answered, so nothing of this snapshot is in flight. Recorded as
                # the answer was read (issue #4117).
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
                # TIMEOUT, not disconnect: the worker is still uploading. Do NOT
                # claim the snapshot was lost, and signal the caller to HOLD the
                # assignment (issue #847) — an upload finishing within the grace
                # margin still publishes successfully while the row is held.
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
                # new session, which retired this snapshot (issue #4007). The
                # Worker sends nothing more of it, though the data plane may
                # still commit a body of it that it holds (``uploads.py``). The
                # reconciler retries on the short grace: the stop again, as that
                # session's registration marked the row unknown (issue #4463),
                # or the snapshot again for a crashed row. A snapshot that fails
                # waits for that upload (``_unless_upload_in_flight``, #4004). A
                # real drop never passes: the teardown fails the snapshot and
                # marks the Worker disconnected with no await between them. The
                # instant is taken before the reads, so any later drop is no
                # earlier than the record, and after the retirement, so the
                # registration's mark is no later than it and leaves it standing.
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
        """``snapshot``, or a hold while the data plane commits its upload (#4004).

        A failed final snapshot does not mean its upload has ended. The Worker's
        command can end at its deadline, or its connection to the data plane can
        be cut, while the API holds the whole body and goes on committing it.
        Released then, the server is open to an at-rest edit or a restore, which
        advances the store, and the commit then loses to it (``stale_generation``)
        with the world since the last periodic snapshot. So a failure first waits
        for the server's uploads from ``worker_id`` that the data plane still has
        in flight, out of what the dispatch left of the snapshot budget, measured
        from ``began`` on the monotonic clock. The stop then takes no longer than
        the budget. An upload still in flight after that holds the server, as a
        timeout does (``upload_may_be_live``), and the stale-stop arm takes the
        snapshot again once its grace lapses. Like a timeout's, the hold is no
        session end: the count of those is forgotten before it (issue #4007).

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
        end (issue #4007).

        ``recorded`` is the row's record as read before the dispatch. The same
        record is not written again, so a hold writes it, and publishes its
        frame, once, unless a COMMIT of it went unanswered. A write that fails
        is logged, not raised, as a refusal's is (issue #4103): the session end
        decides what the caller does, and the next one of the hold that records
        it writes it again. The entity takes the record once the row holds it.

        A COMMIT that fails, or whose caller is cancelled at its await, may
        have landed with its answer unread, and then the row holds the record
        with no frame published. That write is noted
        (``final_snapshot_session_ends``, issue #4507), and the next session
        end that records it writes it even when it reads it recorded, which
        publishes the frame. A COMMIT that returns drops the note at once,
        before the block exits, as ``_commit_refusal`` does (issue #4216).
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
        """Record on the row that the final snapshot was refused (issue #3697).

        A stop refused over a leftover records the refusal the final snapshot
        would draw for it (issue #4596).

        ``recorded`` is the value the row held before the dispatch; an unchanged
        value is not written again, so a refusal repeated every reconciler tick
        costs no write. The write's guard (still stopped, still this Worker's)
        matches under the stop-convergence claim: every release holds the claim,
        and no start places a row that is still assigned. So the entity takes the
        value whether or not the write changed the row.

        A write that fails is logged, not raised (issue #4103): the refusal it
        follows decides what the caller does (the stop that set the intent
        answers, a convergence raises it, and the reconciler classifies it), and
        the database error would otherwise replace it. The row is held all the
        same, since it stays assigned, and keeps ``recorded`` until the next
        refused retry writes the refusal. The entity keeps ``recorded`` too. The
        failed write is recorded (``unannounced_refusals``, issue #4627): a row
        awaiting its hydrate takes no final snapshot, so the release of a stale
        assignment holds it on that record as on a refusal the row records, and
        the next stop sent to it writes the refusal before it is sent, whatever
        the Worker answers (``_redispatch_stop``, issue #4643).

        A COMMIT that fails, or whose caller is cancelled at its await, may
        have landed with its answer unread, and then the row holds the refusal
        with no frame published. That write is recorded
        (``unannounced_refusals``, issue #4152), and the next refused attempt
        writes the refusal as a retry even when it reads it recorded, which
        publishes the frame. An API restart loses the record, and a reload
        then shows the hold.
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
        """Commit the open unit of work, which wrote the refusal (issue #4152).

        A COMMIT that fails, or whose caller is cancelled at its await, may have
        landed with its answer unread, so it is recorded as unannounced. One that
        returns has published the frame, so the record is forgotten at once,
        before the block exits: an exit that raises after it must not leave the
        record behind to repeat the frame (issue #4216).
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
        stop convergence for the server is in flight (issue #3491).
        """

        with self.stop_convergence.claim(server_id):
            return await self._redispatch_stop(
                community_id=community_id, server_id=server_id, force=force
            )

    async def _redispatch_stop(
        self, *, community_id: CommunityId, server_id: ServerId, force: bool
    ) -> Server:
        """Re-send the stop command to an assigned, desired-stopped server.

        The reconciler's stale-intent path (issue #101): the stop intent committed
        (``desired_state=stopped``) and a Worker is still assigned, but the stop was
        never delivered (crash between commit and dispatch) so the Worker keeps the
        process running (observed=running). The intent stands; only the dispatch is
        replayed. The placement-load decrement is **not** repeated here: the
        original stop either already decremented it, or the in-memory count was lost
        to the crash and is rebuilt from the authoritative tally on reconnect — so
        decrementing again would drive the count below the true running total. A
        failed dispatch raises so the caller retries on a later tick.

        An operator stop of the same row runs this too, without the reconciler's
        grace wait (issue #3491); ``force`` is that caller's, the reconciler's
        replay is always graceful.

        On a CONFIRMED stop (success, or SERVER_NOT_FOUND meaning no live instance
        remains) the final snapshot is taken and THEN the assignment is cleared, so
        a later start can re-place under the unassigned-only CAS (issue #206) without
        racing an in-flight upload (issue #847). A failed dispatch keeps the
        assignment for a same-Worker retry.

        It withdraws the intent again, with a bump, before it sends (issue #3766).
        The write that stopped the row may not have bumped yet (a drain whose
        commit has not returned), or may have bumped before its flip was readable
        (a commit cancelled at its await). A start that compares after this bump is
        not sent, and one that compared before it is queued ahead of this stop,
        which then stops it for real. Without it, a newer start could read the
        count a failed start read, and that start's revert could undo it.

        A row awaiting its hydrate whose write of the stop's ``UNAVAILABLE``
        refusal may not have landed (``unannounced_refusals``, issue #4627), and
        that records none, gets that refusal written before the stop is sent,
        whatever the Worker then answers (issue #4643). The row is then held by
        the refusal it records, which the server read and the status frame carry,
        so the WebUI offers the release without the snapshot that the API accepts
        for it. A write that fails again leaves the row held by the record, and
        the stop is sent all the same.
        """

        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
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
            # The refusal whose write may not have landed is owed to the row, so
            # the server read offers the release it is held for (issue #4643).
            await self._record_final_snapshot_refusal(
                server, worker_id, FinalSnapshotRefusal.UNAVAILABLE, recorded=None
            )

        self.stop_refusals.forget(server_id)
        self.unrecorded_stops.forget(server_id)
        outcome = await self.control_plane.stop(
            worker_id=worker_id, server_id=server_id, force=force
        )
        if outcome.success or outcome.status is CommandStatus.SERVER_NOT_FOUND:
            # The Worker ran it, behind any start sent before it (issue #3766).
            self.stop_intents.stop_ran(server_id)
        if not outcome.success and outcome.status is not CommandStatus.SERVER_NOT_FOUND:
            # Keep the verdict current across the reconciler's own retries (issue
            # #2478): a replay the Worker refuses again is still settled, so the next
            # tick stays on the short grace and the per-server backoff — not the full
            # grace — governs the cadence. Recorded as the answer was read, as
            # ``_stop`` records it (issue #4117).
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
                # A leftover the Worker could not end, recorded as ``_stop``
                # records it (issue #4596).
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
            # No live instance remained on the Worker: the same release the direct
            # stop takes for the same answer (issue #2448). The retained scratch may
            # still hold the crash-window working set, so the final snapshot runs
            # BEFORE the guarded clear; see ``_release_after_final_snapshot``.
            await self._release_after_final_snapshot(
                server=server,
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                answered_at=outcome.answered_at,
            )
            return server
        # A confirmed live stop: converge observed=stopped, take the final snapshot,
        # THEN unassign — the same deferred-unassign sequence StopServer.__call__
        # takes (issue #847), so BOTH call sites close the stop→re-place race.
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
        the row: this raises ``WorkerUnavailableError`` instead of releasing
        (issue #3963). So does the owed stop's own final snapshot, once the Worker
        has answered the stop, when it fails on a session end (issue #3981).

        Raises ``LifecycleTransitionConflictError`` without dispatching or releasing
        when another stop convergence for the server is in flight (issue #3491),
        and when a release without the final snapshot finds an upload of the
        server from its Worker in flight (issue #4483).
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

        Originally issue #847 bug 2 (observed=stopped); extended by issue #1599 to
        also cover observed=unknown (a stop interrupted mid-flight by an API restart
        or a worker disconnect), by issue #2439 to cover observed=crashed (the
        process died on its own under a stop intent — typically a stop whose
        dispatch failed, with the process then exiting before the reconciler's
        grace lapsed), and by issue #2452 to cover observed=stopping (a stop whose
        dispatch failed after the worker emitted stopping, with no terminal report
        to follow).

        The reconciler's recovery arm for a stop whose deferred unassign never ran
        — an API crash or an HTTP-task cancellation between the observed=stopped
        commit and the post-snapshot clear in ``_record_stopped_then_final_snapshot``
        leaves the row assigned forever, and an API restart or worker disconnect
        mid-stop leaves (stopped, unknown, assigned). No other path converges
        either triple: ``StartServer`` 409s on the unassigned-only CAS before
        flipping desired, and the sink no longer unassigns from a status report
        (bug 1). This deliberate recovery replaces #217's sink-unassign, which used
        to rescue the case but raced the snapshot window.

        For observed=unknown and observed=stopping the reconciler only routes here
        when the worker is DISCONNECTED; a connected worker takes the
        redispatch_stop path instead. A live TOCTOU guard verifies the worker is
        still disconnected at execution time — if it reconnected between
        list_reconcilable and now, this raises InvalidLifecycleTransitionError so
        the next tick can redispatch_stop. observed=stopping is accepted here (and
        not only observed=unknown) because the disconnect teardown clears the
        registry entry BEFORE its bulk observed=unknown write
        (``mark_disconnected`` then ``mark_worker_servers_unknown``), so the
        reconciler can legitimately read "disconnected" while the row still reads
        stopping; rejecting it would arm a backoff for a row that is genuinely owed
        a release. No final snapshot for either: the process may still be alive (a
        stop that failed after the worker emitted stopping can leave a container
        that survived the kill), so there is no settled working set to capture.
        The stopping leg additionally converges ``observed`` to ``unknown`` in the
        same write as the release, so both legs settle on the identical terminal
        shape — see Step C.

        For observed=stopped with a CONNECTED worker (issue #1004), the final
        snapshot is re-driven before clearing the assignment — the original stop
        wedged between observed=stopped and the post-snapshot clear, so the
        generation was never advanced. Without this, a cross-worker re-placement
        hydrates stale store-gen and rolls back. A worker DISCONNECTED when the
        caller chose this convergence and still at Step A skips the snapshot (the
        worker is gone; same exposure as today, logged loud). Every release made with
        the Worker gone, this one and the unknown and stopping ones, records the
        missing snapshot on the row as ``not_connected`` (issue #3977), unless this
        process knows that Worker holds nothing for the server as of the row's last
        report (issue #4312, ``nothing_held.py``). Every release made without Step
        B's snapshot first reads the data plane's count of the server's uploads
        from that Worker, and while one is still being received or committed it
        raises ``LifecycleTransitionConflictError`` and releases nothing: that
        upload may still publish (issue #4483). A snapshot
        TIMEOUT raises ``WorkerUnavailableError`` so the reconciler backs off, and
        so does a failure whose upload the data plane still commits once the wait
        for it runs out (issue #4004). A
        snapshot the Worker refuses ``BUSY`` or ``UNAVAILABLE`` raises
        :class:`FinalSnapshotRefusedError` before Step C too, keeping the row and
        its recorded refusal for the next retry (issue #3697). Any other snapshot
        failure (TRANSFER_FAILED, etc.) or a benign duplicate
        (working_set_absent) proceeds to clear — ``_final_snapshot`` logs an ordinary
        failure as unconfirmed publication with the cross-worker exposure, and the
        clear records it on the row (issue #3977), or logs the pinned no-working-set
        refusal at INFO.

        observed=crashed (issue #2439) takes that SAME snapshot-then-clear leg,
        and for the same reason: no final snapshot ever ran for this server, and
        the worker still holds the crash-window working set — its scratch is GC'd
        only after a final snapshot publishes, and the crashed instance has been
        dropped from its instance map, so the trigger takes the at-rest snapshot
        path over the retained dir. Re-dispatching the STOP instead is simply a
        wasted round trip: the worker answers SERVER_NOT_FOUND for the forgotten
        instance, and since issue #2448 that answer runs this very leg
        (``_release_after_final_snapshot``) — which is what makes the two release
        paths agree instead of the stop losing the crash-window world.
        ``observed_state`` is deliberately left at crashed on both — the crash is
        the truth about how the process ended and what the operator sees; the row is
        already ``is_at_rest`` and, once unassigned, no longer reconcilable.

        The clear is guarded like the deferred clear (a still desired=stopped row
        still assigned to that worker), and also by the ``observed_at`` Step A read
        (issue #3766): a Worker report that landed since, during Step B's snapshot
        say, leaves the row assigned, and the next reconcile acts on that report.
        The stopping leg's release carries the same guard (issue #3850), so a
        Worker that reconnects after Step A and reports keeps the row too.
        The cached ``observed`` is trusted only as long as nothing has replaced it.
        No placement-load decrement (the stop that wedged the row already
        decremented).

        A cached ``observed`` of stopped or crashed can also predate a start this
        process sent, which the Worker has not reported on yet (issue #3766). A
        withdrawal that sends no stop leaves exactly that: a drain, or a stop whose
        commit raised, landing after the start compared, or a stop the Worker
        refused. Releasing then would leave the launching instance under an
        unassigned row. So while a start sent here has not been followed by a stop
        the Worker ran (``StopIntentCounter.start_may_be_running``), a connected
        Worker is sent a stop instead, through :meth:`_redispatch_stop` with the
        caller's ``force``: queued behind the start, it is a real stop, and if
        nothing launched it is answered ``SERVER_NOT_FOUND`` and released as here.
        A disconnected Worker discarded every command still queued when its
        session ended, so it is released as before, with the exposure the unknown
        leg already accepts.

        A row awaiting its hydrate (``awaiting_hydrate``) gets no final snapshot in
        Step B, and that snapshot is what would ask the Worker to end a container a
        failed start left. So when the row records a refusal, which a stop the
        Worker refused over such a container records (issue #4596), a connected
        Worker is sent the stop again, the same way, and this releases the row
        only once the Worker confirms that stop (issue #4621). A write of the
        refusal that failed (issue #4103) holds the row the same way: this
        process records it (``unannounced_refusals``) until a later write of the
        refusal is confirmed or the row is released (issue #4627).

        A Worker that drops while this runs keeps the row (issue #3963). When the
        caller (``worker_connected``) or Step A found the Worker connected, it is
        owed the final snapshot or the stop, and a Worker whose session has ended
        since may still hold the working set and reconnect seconds later. So the
        release raises ``WorkerUnavailableError`` (``not_connected``) and leaves
        the row assigned: when the Worker reads disconnected after Step A, and when
        Step B's snapshot fails because its session is gone, at dispatch or in
        flight, which also covers a Worker already back on a new session. The
        reconciler counts that as a failed action. After a drop, the next tick
        measures the row's grace from no earlier than the drop, a finished-stop
        record made before it included, so the release without a snapshot waits a
        full grace from it, or longer under the backoff. A Worker already back
        has no drop, and ``_final_snapshot`` recorded the stop for it, so the
        snapshot is retried on the short grace once the backoff allows (issue
        #4007). Both callers pass the connectivity
        they read with the row, since a drop before Step A's read would otherwise
        look like a Worker long gone: the reconciler the one it measured the grace
        on, an operator stop the one it read in its own unit of work. A Worker
        already gone when the operator's stop began is released at once, as
        documented, once no upload of it from that Worker is in flight (above),
        unless the row records a refused final snapshot, or the Worker has not
        registered with this process and a grace has not passed since its
        listener started: that stop never reaches here (issues #4111, #3966).
        The owed stop's own release, once the
        Worker has answered it, keeps the row the same way when its final snapshot
        fails on a session end (issue #3981).

        Step A also withdraws the intent again, with a bump, as
        :meth:`_redispatch_stop` does and for the same reasons: the write that
        stopped the row may not have bumped yet, or may have bumped before its flip
        was readable. A start that compares after the bump is not sent, and one
        that compared before it is noted as sent, which the check above reads in
        the same step.
        """

        # --- Step A: validate the triple ----------------------------------
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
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
            # TOCTOU guard for the unknown (issue #1599) and stopping (issue #2452)
            # cases: the reconciler routes here only when the worker is
            # disconnected, but the worker may have reconnected in between. If so,
            # bail — the next tick will redispatch.
            if server.observed_state in (
                ObservedState.UNKNOWN,
                ObservedState.STOPPING,
            ):
                if seen_connected:
                    raise InvalidLifecycleTransitionError(str(server_id.value))
            # One step, no await: a start compares either before the bump, and is
            # noted as sent here, or after it, and is not sent (issue #3766).
            self.stop_intents.bump(server_id)
            start_may_be_running = self.stop_intents.start_may_be_running(server_id)

        # A Worker the caller or Step A found connected is owed the final snapshot
        # or the stop. If its session has ended since, it may still hold the
        # working set and be back within the disconnected-Worker grace, so the row
        # is kept for that grace, measured from the drop (issue #3963).
        connected = self.control_plane.is_worker_connected(worker_id=worker_id)
        if (worker_connected or seen_connected) and not connected:
            raise WorkerUnavailableError(
                str(worker_id.value), worker_state=UnavailableWorkerState.NOT_CONNECTED
            )

        # A connected Worker here means a stopped or crashed row, or an unknown or
        # stopping one whose Worker reconnected during the unit of work's exit:
        # the next tick would send that one a stop anyway. A row awaiting its
        # hydrate that records a refusal is sent the stop too (issue #4621): Step
        # B takes no final snapshot of it, so nothing else would ask the Worker
        # about the leftover it refused the stop over (issue #4596). So is one
        # whose write of the refusal failed (issues #4103, #4627).
        if connected and (
            start_may_be_running
            or self.unannounced_refusals.held_awaiting_hydrate(server)
        ):
            return await self._redispatch_stop(
                community_id=community_id, server_id=server_id, force=force
            )

        # --- Step B: re-drive the final snapshot when the process is gone and
        # the worker is still reachable (observed stopped, #1004; crashed, #2439)
        snapshot = _FinalSnapshot()
        if (
            server.observed_state in (ObservedState.STOPPED, ObservedState.CRASHED)
            and connected
        ):
            snapshot = await self._final_snapshot(server=server, worker_id=worker_id)
            if snapshot.upload_may_be_live:
                # The connected Worker has not answered the snapshot yet, or the
                # data plane still commits its upload (issue #4004).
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
            # the commit then loses to, with the world it was saving (issue
            # #4483). So the row is kept, with the answer a stop convergence
            # already in flight gets, and the next stop or tick releases it once
            # the upload has settled.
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
                # stop's final snapshot (issue #3977). One that met a session end
                # comes here as ``unknown``, since the disconnect marked the row.
                # A row awaiting its hydrate is owed no snapshot
                # (``_final_snapshot``). Nor is one whose Worker holds nothing for
                # it since the report the row carries: the store already has
                # everything that Worker had (issue #4312).
                snapshot = _FinalSnapshot(
                    failure=FinalSnapshotFailure(
                        reason=_FINAL_SNAPSHOT_NOT_CONNECTED, worker_id=worker_id
                    )
                )

        # --- Step C: clear the assignment ---------------------------------
        # The state the row was wedged at, read before Step C rewrites it: the
        # stopping leg below converges observed, so the log branches must key off
        # the wedge that was recovered, not the state left behind.
        wedged_at = server.observed_state
        if wedged_at is ObservedState.STOPPING:
            # Issue #2452: converge observed to unknown IN THE SAME WRITE as the
            # release. Clearing the assignment alone would leave
            # (stopped, stopping, unassigned) — still not is_at_rest(), so file,
            # backup, restore and delete keep 409ing "unsettled"; matching no
            # list_reconcilable arm, since every stopped-intent arm requires an
            # assignment; and not healed by an API restart either, because
            # reset_unverifiable_observed_states only rewrites ASSIGNED rows. That
            # is this issue's own wedge shape one step over, escapable only by an
            # operator happening to press start. unknown is not a guess: it is what
            # the disconnect's bulk mark_worker_servers_unknown would have recorded,
            # and the TOCTOU guard above has just established the worker really is
            # disconnected. It lands the same terminal shape the #1599 unknown leg
            # produces — at rest, unassigned, startable, claimed by no arm.
            unknown_at = self.clock.now()
            async with self.uow:
                cleared = await self.uow.servers.clear_stale_assignment(
                    server_id,
                    worker_id,
                    # The guard the clear below carries (issue #3850): a report
                    # from a Worker back since Step A matches no row, nor does a
                    # row that moved on otherwise, so it is left untouched.
                    observed_at=server.observed_at,
                    observe_unknown_at=unknown_at,
                )
                if cleared:
                    await _record_final_snapshot(self.uow, server, snapshot)
                await self.uow.commit()
            # Keep the return honest (issue #292): mutate the entity only when the
            # guarded write landed.
            if cleared:
                server.observe(ObservedState.UNKNOWN, unknown_at)
        else:
            # Record a failed release of a stopped or crashed row (issue #3619): the
            # process is gone, and no final snapshot can still be uploading. Step B's
            # own snapshot settled (a timeout raised above), the claim is granted
            # only while no other final snapshot is outstanding, and a release
            # without Step B's snapshot found no upload of the server from the
            # Worker in flight (issue #4483). The stopping leg above and the
            # unknown leg here record nothing: their stop was interrupted, not
            # finished, and the Worker may still be driving it. A release after
            # Step B's snapshot is recorded as its answer was read (issue #4117);
            # one with no snapshot answered, as its write begins.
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
                        await _record_final_snapshot(self.uow, server, snapshot)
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
                # Split on whether the final snapshot actually ran (issue #2448):
                # the recovery is the same either way, but whether the crash-window
                # world survived is not, and the stopped side already says so.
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
                    # lacks (issues #3890, #4312), so the release loses nothing.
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
        this runs. If the server is still in flight — another flow's claim, a
        shielded release, or another outstanding final snapshot — then some other
        upload over the same scratch may be unsettled, and only its own settling
        (or a later reconciler tick) may release the assignment (issue #3491).
        This result is then logged and dropped, not waited on, since it arrives on
        the Worker's inbound stream. Otherwise the release runs under a claim, so
        no flow starts mid-way.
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
        """Release a held assignment on a late final-snapshot result (issue #891).

        The held-snapshot timeout and cancellation paths
        (``_record_stopped_then_final_snapshot``, #847/#901)
        HOLD the row at (stopped, stopped, assigned) for the stale-stop arm to
        clear once grace lapses, because the worker may still be uploading. When the
        worker instead reports the snapshot's outcome LATE — a failure, canonically
        a ``TRANSFER_FAILED`` once its transfer bound aborts the upload (#874/#890)
        but potentially any failure, or a SUCCESS whose response was slow — the
        upload is settled and there is no reason to wait out grace: this releases
        the assignment minutes earlier, exactly what #874's issue text anticipated.

        A late failure does not prove that, though: the Worker's deadline can end
        its command while the data plane still commits the upload (issue #4004).
        While the data plane still has an upload of the server from ``worker_id``
        in flight, a failure releases nothing and records nothing. This runs on the
        Worker's inbound stream, so it does not wait for that upload: the row stays
        held for the stale-stop arm, whose final snapshot waits for it.

        The held row reads ``(stopped, stopped, assigned)`` OR
        ``(stopped, crashed, assigned)``: since issue #2448 both release paths for a
        crashed server hold on the same snapshot timeout, for the same reason, and
        deliberately leave ``observed=crashed`` standing. Rejecting the crashed shape
        made exactly those rows wait out the per-server backoff plus the full grace
        before the stale-stop arm re-drove a snapshot that only meets the benign
        ``working_set_absent`` refusal.

        Reuses the same guarded clear as the deferred unassign and the stale-stop
        arm (``clear_assignment_after_final_snapshot``): it matches only a still
        desired=stopped row still assigned to ``worker_id`` (it ignores ``observed``,
        so it releases either shape unchanged). Passing the REPORTING
        worker enforces the #789 ownership guard at the UPDATE — a forged late result
        from a non-owning worker matches no row — and a row a racing start re-placed
        is likewise left untouched. The load is by id only: the control-plane seam
        carries no community scope, and the server id is authoritative.

        On SUCCESS publication is confirmed, so this is the same release the on-time
        success path runs; on a FAILURE publication of the final snapshot is
        unconfirmed, so a later cross-worker re-placement may lose progression since
        the last periodic snapshot — the documented #845/#847 exposure (a same-worker
        start reuses the retained scratch, #767). It is logged at ERROR as on time,
        in the one line ``_log_failed_final_snapshot`` writes for both, and at INFO
        for the Worker's working_set_absent refusal (issue #2981), and recorded on
        the row as on time (issue #3977). The result
        contains no publication receipt; an operator can inspect authoritative
        Storage's current snapshot to establish what progression it contains before
        recovery.

        The outcome's ``message`` is the Worker's own account of that failure,
        logged verbatim beside the release. The cause is whatever it says — a
        data-plane URL the Worker cannot reach (#2595), an auth error, a storage
        outage — and NOT the transfer bound this line used to assert for every late
        failure, which sent the operator after a cause nobody observed (issue
        #2766).

        ``retry`` marks the servicer's retry of a result whose earlier attempt
        failed (issue #4062). That attempt may have committed the release with
        its answer lost, so a retry also takes a row it finds already unassigned,
        under the same stopped intent, as released, and announces and logs the
        release that attempt could not. It records nothing, and announces the
        final-snapshot record the row holds (issue #4314). That log line says the
        server was found already released, since another flow may have made the
        release.

        ``hold`` is the hold the snapshot was dispatched to settle: the row's
        ``updated_at`` as ``_final_snapshot`` read it (issue #4081). Between a
        failed attempt and its retry, the result's record no longer counts as
        outstanding, so a start can place the server on the same Worker again and
        a stop or a drain hold it there. A retry that finds the row still held by
        ``worker_id`` under another stamp leaves it, release and refusal alike:
        that hold waits on its own snapshot. A first attempt is not checked:
        until the result arrives, its record counts as outstanding, which keeps
        every release from the row, and no start places a row still assigned.
        An edit committed between the attempts also moves the stamp, and leaves
        a row this result still holds to the stale-stop arm.

        A late refusal that keeps the Worker (``BUSY`` or ``UNAVAILABLE``, issue
        #3697) releases nothing: the row is held exactly as on a refusal answered
        in time, records the refusal, and the refusal is recorded for the
        reconciler, whose stale-stop arm retries the snapshot on the short grace.
        This and ``_final_snapshot`` are the only writers of the recorded refusal,
        both under the stop-convergence claim, so a late refusal never marks a
        newer hold: while another final snapshot of the server is outstanding the
        result is dropped above, and a newer one's answer arrives on the same
        Worker stream behind this result, or not at all once that stream ends.
        A retry of a late refusal takes no unassigned row: it has no release to
        announce, and the row it held was released since. On a row it still
        holds, it announces the refusal even when it finds it recorded, by its
        earlier attempt or before (issue #4104). So does a first attempt that
        follows a write of the refusal, in time or late, whose COMMIT failed
        (issues #4152, #4216), which may have landed unannounced.
        """

        refusal = _FINAL_SNAPSHOT_REFUSALS_KEEPING_THE_WORKER.get(outcome.status)
        # The instant the API read the late result (issue #4117), which each held
        # retry of it carries too.
        answered_at = (
            self.clock.now() if outcome.answered_at is None else outcome.answered_at
        )
        # The late result says the upload settled. If the write fails, record it for
        # the reconciler (issue #3441): only an outage's failure is retried (issue
        # #3614), and only while the Worker's session lasts.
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
                        # commit landing unanswered (issue #4062). A refusal makes
                        # no release, so a row released since holds nothing for it.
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
                    # attempt (issue #4081): a newer hold, which waits on its own
                    # snapshot. This result does not answer it.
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
                    # The data plane still commits the snapshot's upload (issue
                    # #4004). Released now, the server is open to a write that the
                    # commit then loses to. This runs on the Worker's inbound
                    # stream, so it does not wait: the row stays held, with
                    # nothing recorded, for the stale-stop arm.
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
                    # failed may have landed unannounced (issue #4152).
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
                    # which may not have been announced either (issue #4314).
                    if cleared and found_released:
                        await self.uow.servers.announce_final_snapshot_failure(
                            server_id
                        )
                    elif cleared:
                        await _record_final_snapshot(
                            self.uow,
                            server,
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
        if outcome.success:
            # The publish removed the Worker's scratch (issue #4005), so the held
            # entry from before it names a tree that is gone, as on time (the
            # control-plane adapter's ``snapshot``). Not on a row found released:
            # the server may have been placed on this Worker again since the
            # earlier attempt (issue #4081), whose entry this would drop.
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

    The stop half of draining a Worker. It lives here, beside :class:`StopServer`,
    because it IS the stop procedure — the same per-server compare-and-set through
    the same :func:`_mark_stopped` helper — applied to the set of servers a Worker
    holds rather than to one (issue #2578). The fleet context reaches it through its
    own ``AssignedServerStopper`` Port, bound to this use case at the adapter layer,
    so the drain flow composes across the boundary instead of reaching into this
    context's domain.

    Returns the ids whose compare-and-set APPLIED, in the order they were flipped:
    a server a concurrent stop already moved out of running, or one that moved off
    this Worker since it was listed (issue #3792), is skipped (not an error) and NOT
    reported. The caller only counts them: this call drops the placement load of
    each flip itself, as its commit returns (issue #3849). The assignment is left
    intact — the reconciler's
    ``redispatch_stop`` clears it on the confirmed stop, which is also what drives
    the actual graceful stop and its final snapshot; this use case only records the
    intent (see the ``SetWorkerDrain`` module docstring for the convergence model).
    """

    uow: UnitOfWork
    clock: Clock
    control_plane: ControlPlane
    # Bumped for every server this drain withdraws from running (issue #3739,
    # ``stop_intents.py``); the one process-wide instance in production.
    stop_intents: StopIntentCounter = field(default_factory=StopIntentCounter)
    # Held for each listed server from before its compare-and-set through the
    # commit, the bumps and the load decrements (issue #3854,
    # ``start_intent_lock.py``). Process-wide in production, shared with every
    # StartServer; the private default only serves the call sites (unit tests)
    # that never race a start.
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
            # disconnect of its Worker (issue #3925). The listing has no order.
            ordered = sorted(assigned, key=lambda server: server.id.value)
            async with AsyncExitStack() as held:
                # Every lock before any write (issue #3854), so the drain holds no
                # row lock while it waits for one: the start or revert holding it
                # writes that server's row.
                for server in ordered:
                    await held.enter_async_context(
                        self.start_intent_lock.hold(server.id)
                    )
                for server in ordered:
                    if await _mark_stopped(self.uow, server, at=self.clock.now()):
                        stopped.append(server)
                # Withdrawn, as in ``StopServer`` (issue #3739): a start of one of
                # these intents that has not sent yet sees it, and one that has is
                # ahead of the stop the reconciler sends. A commit that raises may
                # have landed, so it bumps too, at the same cost: if it truly
                # failed, an in-flight start is refused and waits for the
                # reconciler's re-send. Each bump records the stamp its flip wrote,
                # as a stop's does (issue #4024).
                try:
                    await self.uow.commit()
                finally:
                    for server in stopped:
                        self.stop_intents.bump(server.id, flipped_at=server.updated_at)
                # Each flip's load drops as the commit returns, before the unit of
                # work's exit, as in ``StopServer`` (#840, issue #3849), and not on
                # a commit that raises. Still under the locks: a newer start of one
                # of these servers reads its count after the bump above and
                # confirms its load after this, so neither lands on its intent.
                for server in stopped:
                    self.control_plane.decrement_assignment(
                        worker_id=worker_id, server_id=server.id
                    )
        return [server.id for server in stopped]


@dataclass(frozen=True)
class RestartServer:
    """Restart a running server in place (server:restart, FR-SRV-2).

    Nothing to compensate on a failed dispatch (issue #2435): restart commits no
    desired-state change — the compare-and-set below only asserts the row is
    still running on the Worker it read — and ``desired_state=running`` remains
    the correct intent whatever the Worker did, including the case where it
    stopped the server and failed to relaunch it. The reconciler converges that
    from the same row.

    The player-group files the server is owed ride the restart (issue #3271).
    The Worker writes them into its own working set once the stop has confirmed
    and before the relaunch, so nothing is written to the store and nothing is
    hydrated. Their marks clear only when the restart succeeds. A write that fails
    fails the restart with the Worker's file refusal, and the server is left
    stopped, as after any failed relaunch; the reconciler's ``redispatch_start``
    then carries the same files on its start.
    """

    uow: UnitOfWork
    control_plane: ControlPlane
    clock: Clock
    # The RCON password of the server.properties seed each restart carries
    # (issue #4769).
    token_generator: Callable[[], str] = field(default=new_rcon_password)

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
            if (
                server.desired_state is not DesiredState.RUNNING
                or server.assigned_worker_id is None
            ):
                raise InvalidLifecycleTransitionError(str(server_id.value))
            worker_id = server.assigned_worker_id
            # Restart keeps desired=running; the compare-and-set asserts the row
            # is still running before we dispatch, so a stop that won a concurrent
            # race turns this into a transition conflict rather than a restart of
            # a server already moving to stopped (FR-SRV-2). It asserts the
            # Worker too: a failed placement's undo, or a placement elsewhere
            # after it, turns this into the same conflict, rather than writing
            # this read's Worker back onto the row and restarting a server that
            # Worker does not run (issue #3792).
            server.updated_at = self.clock.now()
            applied = await self.uow.servers.update_lifecycle(
                server,
                expected_from=DesiredState.RUNNING,
                expected_assigned_worker_id=worker_id,
            )
            if not applied:
                raise LifecycleTransitionConflictError(str(server_id.value))
            owed_marks, owed_edits = await render_pending_group_files(
                self.uow, server_id
            )
            await self.uow.commit()

        # A fresh seed, as a start's (``StartServer._launch``), so the restart
        # rotates the RCON password too (issue #4769). The Worker applies it
        # instead of the one its start carried. A row with no assigned port
        # (#310) has nothing to seed, and the relaunch applies the start's.
        seed = (
            new_server_properties(
                game_port=server.game_port, rcon_password=self.token_generator()
            )
            if server.game_port is not None
            else b""
        )
        # The relaunch is not noted as a sent start (issue #3766). In-process, the
        # entry the server's own start left covers it; after an API restart it is
        # not covered (issue #3854).
        outcome = await self.control_plane.restart(
            worker_id=worker_id,
            server_id=server_id,
            edits=owed_edits,
            server_properties_seed=seed,
        )
        if is_working_set_absent_refusal(outcome):
            # The Worker refused the RELAUNCH because the id's working set is not on
            # its disk (issue #2802). This arm must precede the generic
            # SERVER_NOT_FOUND one below, which would otherwise call this
            # "not running" — a statement about a server THIS restart just stopped,
            # sending the operator to look at lifecycle state while a scratch disk is
            # being destroyed underneath a live Worker.
            #
            # The refusal is emitted after the stop confirmed, which is deliberate on
            # the Worker side: any recovery needs the server stopped, and the on-disk
            # world is already forfeit. So there is nothing to re-dispatch from here.
            # The corrective path is assembled from shipped parts: the row keeps
            # desired=running and its assignment (restart commits no desired-state
            # change — see the class docstring — and this arm adds none), so the
            # reconciler selects desired=running / observed=stopped and calls
            # ``redispatch_start``; that start's own skip-hydrate decision meets the
            # SAME guard and ``_launch``'s #2499 replay re-launches WITH the full
            # hydrate. The result is stop (this restart's own) -> hydrate -> start.
            #
            # Log it: the condition means a live Worker's scratch was destroyed out
            # of band, and a self-healing recovery nobody can see is how the next
            # occurrence gets harder to diagnose (the #2499 loud-recovery doctrine).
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
            # restart. Its handleRestart returns SERVER_NOT_FOUND (takeNotFound),
            # never INVALID_STATE, for that case — an in-flight command is BUSY
            # instead, precisely so this status stays unambiguous
            # (worker/internal/application/instancemanager/instancemanager.go,
            # handleRestart). Surface it as not-running, exactly as
            # SendServerCommand does for the same outcome (issue #2441), rather
            # than letting it fall into the unclassified ``command_failed``
            # catch-all, which is reserved for outcomes with no nameable cause
            # (issue #2434).
            #
            # The status does not say WHY there is no instance: the id was never
            # started on this Worker, or the process crashed (``pump`` drops a
            # crashed instance from the map via ``forgetIf``). Both are genuinely
            # down, so "not running" is true of them, and it is the Worker's own
            # wording ("instancemanager: server not running"). The third case —
            # a recorded failed-stop orphan, which may still be alive — is NOT
            # here: it answers INVALID_STATE (issue #2466, next arm).
            #
            # No state change to undo: restart commits none (see the class
            # docstring), so this only reports.
            raise ServerNotRunningError(str(server_id.value))
        if outcome.status is CommandStatus.INVALID_STATE:
            # The Worker holds a failed-stop orphan for this id: an instance whose
            # driver Stop could not confirm termination, so its process is probably
            # still alive, holding its port and writing its world (issue #2466).
            # ``handleRestart`` refuses the restart over it — the orphan is left for
            # the stop-retry path — and INVALID_STATE is the only way a restart
            # reaches this line, so the reason is unambiguous: the running/reserved
            # cases answer ok / BUSY, and a genuinely unknown id SERVER_NOT_FOUND.
            #
            # It must NOT be reported as not-running (the operator would read a
            # live server as down) and must not fall into ``command_failed``, whose
            # message sends the operator to check a state that is not the problem.
            # Naming it lets the client say the honest thing: stop the server again
            # to retry the termination.
            raise _dispatch_failure(
                server_id=server_id,
                kind="RestartServer",
                outcome=outcome,
                reason=FAILED_STOP_ORPHAN_REASON,
            )
        if not outcome.success:
            # The relaunch refused over a torn set leaves the server down, as
            # every relaunch refusal does, and held (issue #3204).
            await _hold_torn_working_set(self.uow, server_id, worker_id, outcome)
            raise _dispatch_failure(
                server_id=server_id, kind="RestartServer", outcome=outcome
            )
        await _clear_applied_group_files(self.uow, server_id, owed_marks)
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
            # line stored before that bound existed -- a schedule's command or
            # warning message (issue #3363). Nothing is sent: the game server
            # would drop the RCON connection on it without answering.
            raise CommandDispatchError(
                f"console line is {size} bytes, over the "
                f"{MAX_CONSOLE_LINE_BYTES}-byte limit",
                reason="console_line_too_long",
            )
        async with self.uow:
            server = await _load(self.uow, community_id, server_id)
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
            # dispatch: the Worker's handleServerCommand returns SERVER_NOT_FOUND
            # for a target it holds no instance for and knows nothing else about
            # (worker/internal/application/instancemanager/instancemanager.go,
            # notRunningRefusal, pinned by the #204 contract guard). Surface it as
            # not-running.
            raise ServerNotRunningError(str(server_id.value))
        if outcome.status is CommandStatus.INVALID_STATE:
            # The same check found a failed-stop orphan instead: the process is
            # probably still alive, so the console must not answer "not running"
            # about it (issue #2466). INVALID_STATE is the only other refusal
            # ``handleServerCommand`` can produce, so the reason is unambiguous.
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
