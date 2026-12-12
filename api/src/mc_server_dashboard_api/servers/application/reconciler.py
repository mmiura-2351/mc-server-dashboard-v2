"""Background reconciler for desired/observed divergence and stale intents (#101).

The lifecycle layer commits intent then dispatches, compensating on a failed
dispatch (``lifecycle.py``). Two windows survive that design and are documented
there: (a) a crash between the commit and the dispatch leaves a durable intent
that was never sent; (b) a compensation failure leaves ``desired=running`` with no
assigned Worker. Both surface as the operator's intent (``desired_state``) not
matching the last Worker-reported reality (``observed_state``), and nothing acts
on them in-line. This reconciler closes the gap: each tick it finds the diverged
servers and replays the owed intent through the lifecycle use cases.

Divergence matrix (per candidate, after a grace window has lapsed):

- ``desired=running``, assigned Worker connected, observed not in
  ``{starting, running}`` -> re-dispatch the start (hydrate-then-start). Guarded
  to observed-not-running because the Worker's instance manager rejects a
  double-start with ``INVALID_STATE``; we only replay when the Worker is not
  already running it. ``restarting`` is in the wire and DB set of observed states
  but has no producer today (no Worker driver emits it and no API path writes it),
  so a row in that state is treated as not running. One ``crashed`` row is
  skipped instead (issue #3281, ``Server.crash_not_restarted``): a crash whose
  stored reason the Worker reports without retrying (the Forge installer out of
  memory, or unable to run on the selected Java), reported after the row's
  ``updated_at``. The next attempt fails the same way, so the server stays
  crashed until an operator stops it and starts it again. ``updated_at`` is
  bumped by every intent commit and edit of the row (``update`` and
  ``update_lifecycle``; an observed-state report, a release or a hold's record
  leaves it), so besides that start (whose replay, if its answer was lost, must
  not be held back) an edit, a rename, a Geyser install or
  removal or a backup restore that moves the Bedrock port, the Bedrock gate-flip
  sweep and a refused restart each re-arm one restart: one more failing attempt,
  never a loop.
- ``desired=running``, no assigned Worker (compensation-failure orphan) -> run
  the normal placement + dispatch path. Assignment stickiness invariant (issue
  #101): once ``place_and_start`` has SENT a start command for this server it KEEPS
  the assignment even on a timeout/lost-response failure, so subsequent ticks take
  the ``redispatch_start`` path to the SAME Worker rather than re-placing on a
  different one. The reconciler never places a started server on a different Worker
  until a stop's release clears the assignment (a Worker disconnect does not clear
  it) — otherwise the Worker's per-process double-start guard would not catch a
  second live instance on another Worker. For the same reason it keeps the
  assignment, sends no start and records observed=running when the placed Worker
  refuses the hydrate ``INVALID_STATE``, because it already runs the server (issue
  #3865); that counts as success, not toward the backoff. It also keeps the
  assignment, and records observed=unknown, when that Worker refuses the hydrate
  ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED``, which leaves an instance there possible
  (issue #3890). The refusal is handled below as any start's is, and the next tick
  past the grace takes ``redispatch_start`` to that same Worker.
- ``desired=stopped`` but observed ``running`` on a connected Worker -> re-dispatch
  the stop. Its final snapshot follows the Worker's answer, and one that fails
  because the Worker's session ended keeps the row as in the arm below: the action
  fails, and the row waits for the Worker (issue #3981).
- ``desired=stopped``, observed ``stopped``, still assigned -> re-drive the final
  snapshot (if the Worker is connected) THEN clear the assignment (issue #847 bug 2,
  issue #1004). A stop whose deferred unassign never ran (an API crash or an
  HTTP-task cancellation mid final-snapshot) wedges here; no other path converges it
  (``StartServer`` 409s on the unassigned-only CAS before flipping desired, and the
  sink no longer unassigns). The snapshot leg dispatches to a connected Worker so the
  store generation advances before a cross-worker re-placement can hydrate; a
  disconnected Worker skips the snapshot and clears directly (same exposure as
  before, logged loud). A Worker that drops while the action runs, after the tick
  found it connected, keeps the row: the action fails, and the row then waits the
  disconnected-Worker grace below, from the drop (issue #3963). A final snapshot
  the Worker refuses ``BUSY`` or ``UNAVAILABLE`` keeps the row too, with the
  refusal recorded on it (issue #3697): the action fails, and the next retry
  takes the short grace below, with no bound on the retries.
- ``desired=stopped``, observed ``unknown``, still assigned (issue #1599): a stop
  interrupted mid-flight (API restart maps STOPPING->unknown, or worker disconnect
  sets unknown without unassigning). Connected Worker -> redispatch the stop.
  Disconnected Worker -> clear the assignment (DB-only; same as the stopped wedge).
- ``desired=stopped``, observed ``crashed``, still assigned (issue #2439): the
  process died on its own under a stop intent — the usual route is a stop whose
  dispatch failed (leaving the reconcilable ``(stopped, running, assigned)``) with
  the process then exiting before grace lapsed. Same action as the stopped wedge:
  final snapshot on a connected Worker, THEN clear the assignment. Deliberately not
  ``redispatch_stop`` — the process is gone and the Worker has forgotten the crashed
  instance, so a stop would answer SERVER_NOT_FOUND and reach the same release leg
  the long way round (issue #2448 made that answer snapshot-then-clear too, so the
  paths agree rather than one of them losing the crash-window working set).
  ``observed`` stays ``crashed`` on either: it is the
  truth about how the process ended, and once unassigned the row is settled.
  This arm is the one whose absence WEDGED a server: ``crashed`` is terminal, so
  no further Worker report follows and the API-restart reset leaves it alone as
  still-truthful, while ``is_at_rest()`` reads true so nothing else flagged it —
  the row sat unstartable (every start 409'd on the unassigned-only CAS) for as
  long as the owning Worker stayed connected.
- ``desired=stopped``, observed ``stopping``, still assigned (issue #2452): a stop
  whose DISPATCH failed after the Worker emitted ``stopping`` on entry to its
  ``Stop``. Same action split as the ``unknown`` arm: connected Worker ->
  redispatch the stop (which retries the stop for real, reaching the orphan branch
  of the Worker's ``takeStoppableReserve`` — also what retires the Worker-side
  orphan record); disconnected Worker -> clear the assignment AND converge
  ``observed`` to ``unknown``, so the released row is at rest rather than stranded
  at ``(stopped, stopping, unassigned)`` — the same terminal shape the ``unknown``
  leg reaches. This arm wedged the
  row TOTALLY: unlike the ``crashed`` wedge the row is not even ``is_at_rest()``,
  so file, backup, restore and delete all 409 "unsettled" on top of every
  lifecycle action being refused. Its absence was masked by a docstring premise
  that turned out to be false — that a transitional observed state under a stopped
  intent "cannot persist" because the Worker's in-flight operation always settles
  into a terminal state whose report moves the row onto another arm. Both of the
  Worker's ``Stop`` failure paths restore the pre-stop state WITHOUT emitting, so
  no terminal report follows a failed stop. ``starting`` and ``restarting`` stay
  excluded for reasons of their own: a launch under a stop intent really does
  settle (to ``running``/``crashed``, landing on an arm above), and ``restarting``
  has no producer (see the first arm).
- Disconnected Worker -> skip (``desired=running`` side only):
  ``observed=unknown`` is expected while the Worker is gone, and the reconnect
  assignment rebuild owns that case (FR-WRK-4). For a Worker that never
  reconnects nothing re-places the server: an operator stop releases it (the
  ``unknown`` arm above, after the grace or at once on a second stop), and a start
  then places it elsewhere (CONFIGURATION.md Section 5.6; an automatic recovery is
  issue #3809). A second stop of a server held by a refused final snapshot
  releases nothing (issue #4111); the grace or the release without the snapshot
  does. The orphan path has no assigned Worker, so it is unaffected by this
  skip.

Grace window — a divergence is acted on only once it has persisted past a grace
(measured from ``max(updated_at, observed_at or updated_at)`` — the later of the
last intent commit and the last Worker report). This gives the normal in-flight
path time to converge (a start that is mid-launch reports ``starting``, not a
divergence) before the reconciler intervenes. The grace is per-action (issue
#999): a ``redispatch_start`` whose assigned Worker is connected AND already holds
a fresh-enough working set will SKIP hydrate (the same ``may_skip_hydrate``
predicate the lifecycle uses, #763, #4005), so it is command-only and gets the short
``held_start_grace_seconds`` — the full hydrate-based grace is pure dead waiting
there, and the cross-worker duplicate-live-instance race the long grace guards
cannot occur on a re-dispatch to the SAME connected Worker. Every other path
(``place_and_start``, a non-held ``redispatch_start`` that will hydrate, and both
stop-side actions) keeps the full ``grace_seconds``, preserving the #822
duplicate-start and #847 stale-snapshot floors.

A row whose assigned Worker is not connected is measured from no earlier than the
instant this process's control-plane listener started (issue #3916). The first
tick runs as the API starts, before any Worker has registered with it, so without
that floor a stopped-intent row whose grace lapsed while no API ran would be
released without its final snapshot or its stop, though its Worker is back seconds
later. Every Worker thus gets a full grace to re-register after any API start,
graceful or a crash. A connected Worker's rows are measured as before.

Such a row is also measured from no earlier than the instant its Worker first
read disconnected: the end of its session, or the lapse of its heartbeats, which
the registry reports before the teardown runs (issue #3963). The teardown's bulk
write restamps the Worker's rows, but until it lands, or when it fails, a row
still carries its stamp from before the drop, and a tick in that window would
release it at once without its final snapshot. When the write fails, the tick
makes it itself once the session has been over for the heartbeat timeout,
stamped with the session's end, the stamp the teardown would have given the
row (issue #4130, ``RunReconcilerTick._mark_gone_workers_unknown``).

The tick reads each row's Worker once, its connectivity and then its drop
instant, and the grace, the finished-stop record below and the release's routing
all use that one reading (issue #3981). The registry derives a heartbeat lapse
from the wall clock at each read, so two reads with no await between them can
still disagree, and a release routed on a disconnected Worker after a grace
measured on a connected one would go out at once without its final snapshot.

That held predicate used to be near-dead: the held inventory was frozen at Worker
registration, so every server placed since reported nothing held and took the full
grace unconditionally. #2477 made it answer for those servers too (a successful
hydrate now refreshes the inventory), so the short grace is genuinely reachable
between a start and the next published snapshot — after which the entry ages back to
stale and the full grace returns until the next hydrate.

A second short grace is per-action in the same way (issue #2478): a
``redispatch_stop`` whose PREVIOUS stop dispatch the Worker REFUSED gets
``refused_stop_grace_seconds``. State the safety property rather than the number.
The only thing the full grace protects on THIS path is the #930 floor
``grace_seconds > stop_timeout_seconds`` — while a stop's first dispatch is in
flight the row stays diverged, so without the wait the reconciler would re-send
the same stop before the first round trip settles. A returned refusal IS that
round trip ending, so the floor's premise is void and the remaining wait is dead
time; the protection is not weakened, it is satisfied by the answer instead of by
waiting. The refusal must also not be ``BUSY``, which is the Worker's reservation
guard reporting that another mutating command IS in flight for the id (#824) —
after #2475/#2476 typically its own converger resolving a failed-stop orphan,
whose cadence is the converger's, not the reconciler's. And it must still be the
most recent thing known about the row: any newer intent commit or Worker report
supersedes it and the full grace returns. The one exception is an ``EXPIRED``
refusal (issue #3682). The Worker answers it in time only once the server's lane
frees, usually as the command ahead of it reports, so a Worker report lands with
the refusal. ``EXPIRED`` proves the stop was never applied, so a later report that
the server is still ``running`` does not supersede it; only a newer intent commit
does, and the short grace still runs from that report. An ``EXPIRED`` answer that
arrives after the dispatch timed out is recorded too, flagged late, when it answers
the server's latest stop dispatch (issue #3736). It counts only on a row observed
``running``, under the same rule. On a row in any other state it does not count at
all, and that stop waits the full grace. The other two terms of the boot-time
floor are untouched, because neither belongs to this path — #822 (duplicate start)
to ``place_and_start`` / ``redispatch_start``, #847 (stale snapshot) to
``clear_stale_assignment``. A stop divergence with NO recorded refusal is the case
the full grace was chosen for and keeps it: the command may never have been sent
(the crash between commit and dispatch above), or its response may have been lost,
and the row alone cannot tell those from a refusal — see
``stop_dispatch_refusals.py``.

The same short grace also covers a stop that FINISHED but whose write failed (issue
#3441), for either stop-side action. The Worker confirmed the stop, a late result
reported that the abandoned final snapshot settled, or the stale-assignment release
of a row the Worker reported stopped or crashed ran (issue #3619), but the API's
write after it failed (canonically a database outage). The row is left diverged and
assigned, and looks just like a stop that may never have been sent.
``unrecorded_stops.py`` records the failure only while nothing is in flight: the
stop's round trip has ended or the process was reported gone (#930), and no final
snapshot can still be uploading (#847). Both stop-side floors are therefore met, so
``redispatch_stop`` and ``clear_stale_assignment`` both take
``refused_stop_grace_seconds``. The owed action is the one the table above selects.
The record is dropped before every stop or final-snapshot dispatch, and any newer
intent commit or Worker report supersedes it, with no ``EXPIRED`` exception, as
does a later disconnect of the row's Worker (issue #3963). The record carries the
instant the API read the Worker's answer its failed write follows (issue #4117),
as a refusal's record does, or, after no answer, the instant that write began, so
a disconnect after that instant, before the write or while it fails, is later
than it (issue #3981). A Worker report is stamped as it is read, so one read
after that answer supersedes the record, however long the answer waited to be
handled. It is not persisted, so
after an API restart the full grace applies again.

The record also covers a final snapshot the Worker REFUSED ``BUSY`` or
``UNAVAILABLE`` (issue #3697), which holds the row instead of releasing it. The
refusal is recorded once it is answered, and again on every refused retry, so the
stale-stop arm retries the snapshot on the short grace rather than the full one.
The record only selects that grace, which is measured from the row's last report
or intent commit (``_since``), not from the refusal.
The #930 floor is met, since the Worker answered, and so is #847 in the form it
takes here: the short grace only re-drives the snapshot, and the row is released
only once a snapshot settles. A refusal is superseded like any record, a later
drop of the Worker included. That Worker may be back with the working set, so the
row then waits a full grace from the drop, after which the disconnected-Worker leg
releases it without the snapshot (PM ruling 2(a) on #3697). Every other release of
a refusal-held row follows a settled snapshot or an operator's release without it
(``ReleaseHeldServer``): an operator's stop while that Worker is gone releases
nothing (issue #4111), so this leg is the one release without the snapshot that
no operator asked for. The hold itself is the row shape and its recorded refusal,
which an API restart keeps, as does a retry left unanswered; only the short grace
is lost with the record.

The record also covers a final snapshot that a reconnect retired (issue #4007).
The Worker's new session registered before the API read it disconnected, so the
Worker reads connected with no drop instant, and it sends nothing more of the
snapshot, though the data plane may still commit a body of it that it holds. The
row is held as after any session end, and the record lets the stale-stop arm
retry on the short grace rather than the full one. The registration that brought
the Worker back marked the row ``unknown`` before it retired the snapshot (issue
#4463), unless the row reads ``crashed``. So the retry sends the stop again, and
the Worker's ``SERVER_NOT_FOUND`` answer takes the snapshot; a ``crashed`` row
gets the snapshot again. Both floors hold: the Worker answered the stop or
reported the process gone, so no stop of this flow is still running, it is
sending nothing of the snapshot, and a snapshot that fails waits for that upload
(issue #4004). A session end the API saw as a drop is not recorded, so that row
still waits a full grace from the drop.

Widening WHERE the predicate is true does not widen WHAT the short grace assumes.
The two gates it rides on are unchanged, and they are what the long grace's floors
actually rest on: the re-dispatch goes to the SAME connected
Worker — so the cross-worker duplicate-live-instance race (#822) is structurally
impossible, its double-start guard rejecting a second live start — and it is
command-only, so the round trip it must outlast is a start command, not a hydrate.
``held_start_grace_seconds`` has its own boot-time floor above
``command_timeout_seconds`` for exactly that budget. The one case that does hydrate
under this grace is the corrective replay (issue #2499): the Worker answers the
command-only start by refusing it, which is proof the premise of the short grace —
that this Worker holds the working set — was false, so the extra round trip is the
recovery rather than a cost the grace was meant to cover, and the per-server backoff
below bounds it. The #847 stale-snapshot floor
belongs to the stop side and to ``place_and_start``, neither of which can take the
short grace.

A restart's stop leg is the one divergence neither start grace was sized for (issue
#3209). ``RestartServer`` commits no desired-state change, so for as long as its
stop leg runs — the pre-stop flush plus the docker-stop escalation, 520 s at worst,
550 s with the save-on restore after a failed stop — the row reads
``desired=running`` / ``observed=stopping``, which is a ``redispatch_start``
candidate, and the short held-start grace (sized for a start
command) lapses well inside it. Nothing is double-started by a start sent then,
but it cannot succeed either. On the session the restart arrived on, the Worker
runs one server's commands serially (its per-server lane), so the start queues
behind the restart: the API's dispatch times out after ``command_timeout_seconds``
— a failure that counts toward the backoff below — and the queued start is only
answered, ``INVALID_STATE`` "already running", once the relaunch is done. On a new
session (after a reconnect) there is no queue to join, and the start meets the
reservation the restart holds from its first step to its relaunch and is refused
``BUSY``. Either way the dispatch is pointless. A ``redispatch_start`` at a row
observed ``stopping`` therefore waits at least ``restart_timeout_seconds`` — the
budget the restart dispatch itself runs under (#2774) — whichever grace it would
otherwise take. It is measured like every grace, from the row's last report or
intent commit, which for this row is the ``stopping`` report the Worker emits once
on entry to each stop attempt, so the wait starts when the stop leg does. Standing
back that long is safe because a row reads ``(running, stopping)`` only while the
Worker is itself still driving a stop. Besides the in-flight restart there is one
other source: a restart whose stop could not confirm termination, which leaves a
failed-stop orphan the Worker's converger keeps retrying. Each retry re-emits
``stopping`` and the orphan guard refuses the start ``BUSY`` throughout, until the
orphan settles into a ``stopped`` or ``unknown`` report — a different observed state, so
the ordinary grace applies again. A plain stop is not a source (it commits
``desired=stopped`` and is never reverted), and neither is a Worker that died or
dropped its session mid-restart: the disconnect and the API-restart reset both
rewrite the row to ``unknown``. Past the budget with no fresh report the start is
re-dispatched as before. The lapse is permission to retry, not proof that the
Worker finished: its stop is detached from the caller and runs on its own
deadlines, so the API's budget says nothing about it. What keeps that retry safe
is unchanged and is all on the Worker: the per-server lane serialises it behind a
restart still running on the same session, and the reservation and orphan guards
refuse it ``BUSY`` while either holds the id.

Per-server exponential backoff — a failed action is not retried until a growing
window (``backoff_base_seconds`` doubled per consecutive failure, capped at
``backoff_max_seconds``) has lapsed, so a persistently failing server does not
thrash the fleet every tick. The backoff state is in-memory (a per-server map),
mirroring the snapshot scheduler's in-memory due-tracking: a restart forgets it,
which only means the first post-restart tick may retry sooner — acceptable, and
the divergence itself is still durable in the DB. A successful action clears the
entry — except a start re-dispatched at a server still observed ``crashed``, which
is a retry of a launch that evidently died: the dispatch succeeds (the Worker
launches the container) but the process crashes again, so it is counted as a
failure and backs off, damping the boot-crash loop (#343).

A server that stays converged also clears its entry (issue #3303), however it got
there: a restart completing by itself, an operator's fix, a dispatch that failed
only by losing its response. Otherwise a later, unrelated divergence would start
from the old failure count, up to ``backoff_max_seconds``. Converged means settled,
not merely absent or skipped: ``desired=running`` observed ``running`` on its
assigned Worker, or ``desired=stopped`` released and at rest. A converged row is
never a ``list_reconcilable`` candidate, so each tick also reads the row of every
server holding an entry that the candidate set left out. The entry is forgotten
only once consecutive ticks have read the row settled for at least the window the
entry last applied: a server must stay healthy as long as it was backed off.
Reading it settled once is not enough, because a server that crashes some time
after reaching ``running`` would then restart from the base on every cycle. Any
tick that finds the row a candidate or unsettled restarts that count. The mark is
kept in the entry rather than derived from ``observed_at``, which every Worker
report rewrites, including a same-state report such as the status resync on each
new session, and which says nothing about when a stopped row was released. Because
each crash cycle transits through ``starting`` (when the row briefly drops out of
``list_reconcilable``), the entry must NOT be cleared just because the server is
momentarily absent, or the failure count would reset every cycle and never grow. A
row skipped by a guard or a grace window, or a stop still converging, keeps its
entry too. A deleted server's entry is dropped on the first tick that finds the row
gone. Every other entry is time-expired: dropped once ``now`` is past the later of
``next_eligible_at`` and the last tick that read the row settled by
``backoff_max_seconds`` of slack, while a still-flapping server re-arrives and
refreshes ``next_eligible_at`` long before then, so its backoff keeps growing up to
``backoff_max_seconds``. A settled read counts as re-arriving too, so an entry in a
settled run never expires, and neither does one whose run a crash has just broken:
only a full settled window forgives the history. The map does not grow without
bound.

A start the Worker refuses ``BUSY`` is neither a failure nor a success for this
purpose (issue #3209): the entry is left exactly as it was. ``BUSY`` says the id is
not free YET — a command still in flight, or a failed-stop orphan the Worker is
converging — and that this same start will be accepted once it settles, so there is
nothing to damp, and counting it arms a window that outlives the busy one: the
server then stays down for the rest of a backoff earned while the Worker was only
busy. Two sources reach the reconciler: a start on a new session after a reconnect
while a command from the previous session still holds the id's reservation (no
queue to join, so it meets the reservation; the Worker's resync reports a stop or
restart leg, issue #3302, so a restart's stop leg is held back as above, but only
for the budget, and a hydrate's reservation is not reported at all), and an orphan
whose fate the Worker cannot determine (reported ``unknown``, probed
indefinitely). The retry cadence for both
is the tick interval. This is NOT what a start sent mid-restart on the restart's
own session meets: that one queues in the Worker's per-server lane and times out,
which is an ordinary failure and backs off — the restart rule above is what keeps
the reconciler from sending it. The Worker does not run it later either: it
answers ``EXPIRED`` once the lane frees, past the command's budget (issue #3305).
An ``EXPIRED`` start or hydrate that arrives while the dispatch still waits is
treated like ``BUSY``: not applied, and accepted on a later tick. Scoped to the
start actions: a stop refused ``BUSY`` keeps its backoff, its cadence being the
Worker converger's (see the refused-stop grace above). An ``UNAVAILABLE`` start or
hydrate is NOT treated like ``BUSY`` (issue #3678): the Worker's daemon did not
answer, or a container a failed start left behind could not be ended, and no other
command holds the id, so nothing says the next attempt succeeds. It counts as a
failure like any other, which is what keeps a hydrate that spends a graceful stop
on an unendable leftover from being re-sent every tick.

A stop-side action whose final snapshot the Worker refused (issue #3697) follows
the same rule by code. ``BUSY`` leaves the entry as it was, so the retry runs on
the tick: it costs the Worker nothing, and a backoff earned while the id was only
busy would keep the server held after it is free. ``UNAVAILABLE`` counts, since
each final snapshot may spend a graceful stop on a leftover the Worker cannot end.
A stop dispatch the Worker refuses ``BUSY`` still counts, as above.

Loud structured logs accompany every action and every failure so an operator can
see the reconciler working (NFR-OBS-1). One bad action is logged and left for a
later tick; it never aborts the rest of the tick.

Per-server actions are dispatched concurrently with a small cap (issue #871).
Processing servers serially head-of-line blocked the whole fleet: a single
legitimate big-world re-hydrate redispatch can hold the lifecycle path for up to
the hydrate budget (~600s, #822/#868), and a stop-side final snapshot for as long
again (#869), delaying every other server's convergence by that whole window.
Each action therefore runs on its OWN unit of work (a fresh use case from a
factory) — required for correctness, because the real ``UnitOfWork`` binds a
single mutable session that two concurrent actions would corrupt, and a bonus for
failure isolation: one action's rolled-back transaction can no longer poison
another's. The fan-out is bounded by a semaphore so the reconciler cannot stampede
the DB pool or the Worker fleet.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.application.command_dispatch import (
    WORKER_BUSY_REASON,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    StartServer,
    StopServer,
    stopped_intent_action,
)
from mc_server_dashboard_api.servers.application.stop_dispatch_refusals import (
    StopDispatchRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandStatus,
    ControlPlane,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    FinalSnapshotRefusedError,
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
)
from mc_server_dashboard_api.servers.domain.store_generation import (
    StoreGenerationReader,
    StoreStamp,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerId,
)

_LOG = logging.getLogger(__name__)

# Observed states under a running intent that mean the server is NOT (yet)
# running: a re-dispatch of start is owed and the Worker will accept it (a
# double-start on a live instance is rejected with INVALID_STATE).
_NOT_RUNNING = (
    ObservedState.STOPPED,
    ObservedState.STOPPING,
    ObservedState.RESTARTING,
    ObservedState.CRASHED,
    ObservedState.UNKNOWN,
)


def _is_settled(server: Server) -> bool:
    """Whether the row is converged: nothing is owed and nothing is in flight."""

    if server.desired_state is DesiredState.RUNNING:
        return (
            server.observed_state is ObservedState.RUNNING
            and server.assigned_worker_id is not None
        )
    return server.is_quiescent()


# Cap on how many per-server actions dispatch concurrently in one tick (#871).
# Small and constant: enough to stop one slow redispatch (a ~600s hydrate or a
# stop-side final snapshot) head-of-line blocking the rest of the fleet, but low
# enough that the reconciler never stampedes the DB connection pool or floods the
# Worker fleet with simultaneous hydrate/snapshot work. Not configurable — there
# is no operational case for tuning a background self-heal's burst width, and a
# knob here would just be one more thing to misset.
_MAX_CONCURRENT_ACTIONS = 4


@dataclass
class _Backoff:
    failures: int
    next_eligible_at: dt.datetime
    # The window this entry last applied, the first tick of the current unbroken
    # run of ticks that read the row settled, and the last tick that read it
    # settled (issue #3303).
    delay: dt.timedelta
    settled_since: dt.datetime | None = None
    last_settled_at: dt.datetime | None = None


@dataclass(frozen=True)
class _GraceDecision:
    """The grace window for a candidate, plus the store stamp it was decided from.

    ``store`` is set ONLY on the SHORT held-start grace (issue #999): the stamp
    that grace was granted on is carried into the ``redispatch_start`` dispatch so
    that use case's own skip-hydrate decision is made from the SAME stamp, never a
    second read that a store bump could have advanced between (issue #2482).
    ``None`` on every other path — the stop-side actions, ``place_and_start``, and
    the non-held full-grace ``redispatch_start`` (which always hydrates, so a
    hydrate is affordable and re-reading is safe).
    """

    grace_seconds: int
    store: StoreStamp | None = None


@dataclass(frozen=True)
class _WorkerReading:
    """One read of a candidate's assigned Worker, shared by its whole decision.

    The registry derives a heartbeat lapse from the wall clock at each read, so
    two reads with no await between them can disagree (issue #3981). The tick
    therefore reads the Worker once per row, and the grace, the finished-stop
    record and the action's routing all use this one reading. ``connected`` is
    read first: a lapse between the two reads then gives a connected Worker with
    a drop instant, which holds the row, never a disconnected one without it,
    which would release it at once. Both are ``False``/``None`` for a row with no
    Worker.
    """

    connected: bool
    dropped_at: dt.datetime | None


@dataclass
class RunReconcilerTick:
    """One pass of the periodic divergence reconciler (issue #101).

    Not frozen: it owns the in-memory per-server backoff map mutated across ticks.
    A single instance is reused for the lifetime of the lifespan loop.
    """

    uow: UnitOfWork
    make_start_server: Callable[[], StartServer]
    make_stop_server: Callable[[], StopServer]
    control_plane: ControlPlane
    store_generation: StoreGenerationReader
    clock: Clock
    stop_refusals: StopDispatchRefusals
    unrecorded_stops: UnrecordedStops
    grace_seconds: int
    held_start_grace_seconds: int
    refused_stop_grace_seconds: int
    restart_timeout_seconds: int
    # How long after a Worker's session ended the tick marks its servers unknown
    # itself (issue #4130, :meth:`_mark_gone_workers_unknown`).
    heartbeat_timeout_seconds: int
    backoff_base_seconds: int
    backoff_max_seconds: int
    # When this process's control-plane listener started: the first instant a
    # Worker could register with it (issue #3916).
    listener_started_at: dt.datetime
    _attempts: dict[ServerId, _Backoff] = field(default_factory=dict)

    async def tick(self) -> None:
        now = self.clock.now()
        await self._mark_gone_workers_unknown(now)
        async with self.uow:
            candidates = await self.uow.servers.list_reconcilable()
            # A converged row is never a candidate, so read each server holding a
            # backoff entry that the candidate set left out (issue #3303).
            listed = {server.id for server in candidates}
            tracked = {
                server_id: await self.uow.servers.get_by_id(server_id)
                for server_id in list(self._attempts)
                if server_id not in listed
            }
        self._forgive_settled(tracked, now)
        self._expire_stale(now)
        # Dispatch the per-server actions concurrently, capped (#871), so one slow
        # redispatch no longer head-of-line blocks the rest of the fleet. Each
        # candidate is distinct here (one row per server in list_reconcilable), so
        # concurrent actions never touch the same server; the only shared state is
        # the in-memory ``_attempts`` map, mutated only between awaits on this one
        # event loop, so a plain dict needs no lock. return_exceptions=True is
        # load-bearing: without it, the first escaped exception would cause gather to
        # return early while sibling tasks keep running past the tick boundary. With
        # it, tick() returns only after every action settles. Results are collected
        # so any Exception that escapes _consider's own handling is logged rather
        # than silently discarded (NFR-OBS-1).
        semaphore = asyncio.Semaphore(_MAX_CONCURRENT_ACTIONS)

        async def _bounded(server: Server) -> None:
            async with semaphore:
                await self._consider(server, now)

        pairs = [(server, _bounded(server)) for server in candidates]
        results = await asyncio.gather(
            *(coro for _, coro in pairs), return_exceptions=True
        )
        for server, result in zip((s for s, _ in pairs), results):
            if isinstance(result, Exception):
                _LOG.exception(
                    "unhandled exception in reconciler tick for server %s",
                    server.id.value,
                    exc_info=result,
                )

    async def _mark_gone_workers_unknown(self, now: dt.datetime) -> None:
        """Mark a gone Worker's servers unknown when its teardown did not (#4130).

        A session's teardown marks its Worker's servers ``unknown``, but its
        write can fail, and after a refused registration it is skipped past
        a bound (issue #4091). Its servers then read their last report, such
        as ``running``, for as long as the Worker stays away. This runs the
        same write for a Worker whose session ended at least
        ``heartbeat_timeout_seconds`` ago with no newer one, so the teardown's
        own write comes first. A Worker whose heartbeats have lapsed still has
        its session until the watchdog ends it.

        The write is stamped with the instant the session ended, which comes
        after every report of that session, so the servers end as the
        teardown's write would have left them: a stopped intent's release
        still waits a full grace from the drop. A report of the Worker's next
        session is stamped later and survives the write (issue #4092), and a
        repeat of it changes nothing.

        A Worker is selected while one of its servers reads a state the write
        changes, neither ``unknown`` nor ``crashed``. A server observed after
        the session's end keeps it selected, although the write leaves that
        server as it is. Since reports and answers are stamped as they are read
        (issues #4117, #4118), only a backwards step of the wall clock between
        that stamp and the session's end leaves a server so. Each tick then
        repeats a write that changes nothing and writes no row again (issue
        #4144). So a mark is logged at INFO only when it changed a server's
        state, and otherwise once at DEBUG. A Worker that has not registered
        with this process has no session end and is left to the startup reset,
        which ran before the first tick. The registry is the process's own, so
        this assumes one API process, as the teardown does.
        """

        async with self.uow:
            worker_ids = await self.uow.servers.workers_with_trusted_observed_state()
        grace = dt.timedelta(seconds=self.heartbeat_timeout_seconds)
        for worker_id in worker_ids:
            ended_at = self.control_plane.worker_session_ended_at(worker_id=worker_id)
            if ended_at is None or now - ended_at < grace:
                continue
            try:
                async with self.uow:
                    marked = await self.uow.servers.mark_worker_servers_unknown(
                        worker_id, ended_at
                    )
                    await self.uow.commit()
            except Exception:  # noqa: BLE001 - never abort the tick
                _LOG.warning(
                    "failed to mark the servers of worker %s unknown; retrying "
                    "next tick",
                    worker_id.value,
                    exc_info=True,
                )
                continue
            if not marked:
                _LOG.debug(
                    "worker %s has had no session since %s; marked none of its "
                    "servers unknown",
                    worker_id.value,
                    ended_at.isoformat(),
                )
                continue
            _LOG.info(
                "worker %s has had no session since %s and %d of its servers still "
                "read their last report; marked them unknown",
                worker_id.value,
                ended_at.isoformat(),
                marked,
            )

    def _forgive_settled(
        self, tracked: dict[ServerId, Server | None], now: dt.datetime
    ) -> None:
        # Forget an entry once its row has read settled for as long as the window
        # it last applied (issue #3303). A candidate or an unsettled row breaks the
        # run, so a crash loop whose uptime is shorter than its backoff keeps
        # escalating even when a tick catches it running. A deleted row can never
        # diverge again, so its entry goes at once.
        for server_id, attempt in list(self._attempts.items()):
            if server_id in tracked and tracked[server_id] is None:
                del self._attempts[server_id]
                continue
            server = tracked.get(server_id)
            if server is None or not _is_settled(server):
                attempt.settled_since = None
                continue
            if attempt.settled_since is None:
                attempt.settled_since = now
            attempt.last_settled_at = now
            if now - attempt.settled_since >= attempt.delay:
                del self._attempts[server_id]

    def _expire_stale(self, now: dt.datetime) -> None:
        # Time-based expiry for entries whose row is neither settled nor deleted
        # (``_forgive_settled`` owns both), so the map does not grow without bound,
        # WITHOUT membership-based cleanup. The slack runs from the later of
        # next_eligible_at and the last settled read: a settled read is the server
        # re-arriving, so an entry in a settled run never expires, and neither does
        # one whose run a crash just broke, which would otherwise forgive the
        # history before a full settled window. A crash-looping server flaps observed
        # crashed -> starting -> crashed; while starting it drops out of
        # list_reconcilable, so a membership check ("absent now") would erase its
        # backoff every cycle and reset the failure count — defeating the
        # exponential growth (#343). Instead an entry survives until well past its
        # own next-eligible instant: a flapping server re-arrives long before then
        # and refreshes next_eligible_at (keeping its count). The slack
        # (backoff_max_seconds) comfortably exceeds the longest plausible absence
        # of a still-diverged server (a slow modded boot sitting in starting).
        expired = [
            server_id
            for server_id, attempt in self._attempts.items()
            if now
            >= max(
                attempt.next_eligible_at,
                attempt.last_settled_at or attempt.next_eligible_at,
            )
            + dt.timedelta(seconds=self.backoff_max_seconds)
        ]
        for server_id in expired:
            del self._attempts[server_id]

    async def _consider(self, server: Server, now: dt.datetime) -> None:
        action = self._action_for(server)
        if action is None:
            return
        worker = self._read_worker(server)
        decision = await self._grace_for(server, action, worker)
        if self._within_grace(server, now, decision.grace_seconds, worker):
            return
        attempt = self._attempts.get(server.id)
        if attempt is not None and now < attempt.next_eligible_at:
            return
        await self._run(server, action, now, decision.store, worker)

    def _read_worker(self, server: Server) -> _WorkerReading:
        worker_id = server.assigned_worker_id
        if worker_id is None:
            return _WorkerReading(connected=False, dropped_at=None)
        connected = self.control_plane.is_worker_connected(worker_id=worker_id)
        return _WorkerReading(
            connected=connected,
            dropped_at=self.control_plane.worker_offline_since(worker_id=worker_id),
        )

    async def _grace_for(
        self, server: Server, action: str, worker: _WorkerReading
    ) -> _GraceDecision:
        # A ``redispatch_stop`` whose previous stop dispatch the Worker RETURNED a
        # refusal for, with nothing learned about the row since (issue #2478), or an
        # EXPIRED one on a row still observed ``running`` with no newer intent commit
        # (issue #3682). The only thing the full grace protects on this path is the #930
        # floor — never re-send a stop whose first dispatch may still be running — and a
        # returned result is the end of that round trip, so the floor is satisfied by
        # the answer instead of by waiting. The other two terms of the boot-time floor
        # belong elsewhere: #822 to the hydrating start paths, #847 to
        # ``clear_stale_assignment``. Neither reaches here.
        if action == "redispatch_stop" and self._previous_stop_refused(server):
            return _GraceDecision(self.refused_stop_grace_seconds)
        # A finished stop whose write after it failed, with nothing learned about
        # the row since (issues #3441, #3619). The record is made only while nothing
        # is in flight: the stop's round trip ended or the process was reported gone
        # (#930), and no final snapshot can still be uploading (#847). Both
        # stop-side floors are met, so either stop-side action takes the same short
        # grace as a refused stop. A final snapshot the Worker refused is recorded
        # the same way (issue #3697): its retry only re-drives the snapshot. So is
        # one a reconnect retired with the Worker back (issue #4007), whose retry
        # sends the stop again to a row that registration marked unknown (#4463).
        if action in (
            "redispatch_stop",
            "clear_stale_assignment",
        ) and self._stop_finished_unrecorded(server, worker.dropped_at):
            return _GraceDecision(self.refused_stop_grace_seconds)
        # Otherwise select the grace per action and held state (issue #999). A
        # ``redispatch_start`` whose assigned Worker is connected (already true here —
        # ``_action_for`` only returns it for a connected Worker) AND already holds a
        # fresh-enough working set will SKIP hydrate, so the start is command-only:
        # the full hydrate-based grace would be pure dead waiting, and the
        # cross-worker duplicate-live-instance race the long grace guards cannot occur
        # on a re-dispatch to the SAME connected Worker (its double-start guard
        # rejects a second live start). Use the short held-start grace there. Every
        # other path — ``place_and_start`` (may place elsewhere, always hydrates), a
        # non-held ``redispatch_start`` (hydrate will run), and the stop-side actions —
        # keeps the full grace, preserving the #822/#847 safety floors.
        if action != "redispatch_start" or server.assigned_worker_id is None:
            return _GraceDecision(self.grace_seconds)
        # ``observed=stopping`` under a running intent is a stop leg the Worker is
        # still driving — a restart's, or its converger's retry of one that failed —
        # and a start cannot succeed for any of it: it queues behind the restart in
        # the Worker's per-server lane and times out, or (new session, orphan) is
        # refused BUSY. So the start waits at least the restart budget, whichever
        # grace it takes below (issue #3209). The lapse only permits a retry; it
        # does not establish that the Worker finished, and the lane plus the
        # reservation/orphan guards are what keep that retry safe.
        floor = (
            self.restart_timeout_seconds
            if server.observed_state is ObservedState.STOPPING
            else 0
        )
        # Read the authoritative stamp ONCE here and carry it in the decision:
        # ``_run`` hands it to ``redispatch_start`` so that use case's own
        # skip-hydrate check is made from this exact stamp, not a second read a
        # store bump could have advanced between (issue #2482) — which would let a
        # redispatch HYDRATE under the short grace granted for a command-only start.
        store = await self.store_generation.current_stamp(
            community_id=server.community_id, server_id=server.id
        )
        if self.control_plane.holds_fresh_working_set(
            worker_id=server.assigned_worker_id,
            server_id=server.id,
            store=store,
        ):
            return _GraceDecision(max(self.held_start_grace_seconds, floor), store)
        # Non-held: the full grace runs and the redispatch WILL hydrate, which is
        # always affordable, so there is nothing to confine — do NOT carry the
        # stamp. Carrying a possibly-older one here could only nudge
        # ``redispatch_start`` toward skip_hydrate (the #696-unsafe direction) for no
        # benefit; ``None`` makes it re-read Storage itself exactly as it did before.
        return _GraceDecision(max(self.grace_seconds, floor))

    def _previous_stop_refused(self, server: Server) -> bool:
        # True when the last stop dispatch was refused by the Worker AND that
        # refusal is still the most recent thing known about the row (issue #2478).
        # Anything newer — a fresh intent commit or a Worker report — supersedes the
        # verdict: what has happened to the server since is unknown again, so the
        # full grace returns. This is also what keeps a stale entry from ever
        # licensing a short grace on a divergence it says nothing about. A tie counts
        # as newer: the refusal is stamped with the instant its answer was read
        # (issue #4117), strictly after the intent commit it answers, and the two
        # read the same clock, so equal instants are that same stop — never a later
        # event the refusal predates.
        #
        # The one exception (issue #3682): an EXPIRED refusal on a row whose CURRENT
        # observed state is ``running`` is superseded only by a newer intent commit,
        # whatever reports came in between. The Worker answers EXPIRED in time only
        # once the server's lane frees, usually as the command ahead of it reports,
        # so a report lands with the refusal rather than after it. EXPIRED proves
        # the stop was never applied, so "still running" tells nothing new. Reading
        # the current state rather than the reports since is safe: both stop
        # dispatch sites and the clear leg's final snapshot forget the entry first,
        # so a surviving entry means this process has dispatched no stop and no
        # final snapshot for the server since the stop that expired. A row observed
        # in any other state keeps the rule above. The grace itself is still
        # measured from the latest report (``_since``).
        #
        # An EXPIRED answer that arrived after the stop timed out (issue #3736)
        # counts only on a row observed ``running``, under the rule above. On a row
        # in any other state it never counts, whatever its instant: the owner's
        # condition for crediting a late answer at all.
        refused_at = self.stop_refusals.refused_at(server.id)
        if refused_at is None:
            return False
        if (
            self.stop_refusals.expired(server.id)
            and server.observed_state is ObservedState.RUNNING
        ):
            return refused_at >= server.updated_at
        if self.stop_refusals.late(server.id):
            return False
        return refused_at >= self._since(server)

    def _stop_finished_unrecorded(
        self, server: Server, dropped_at: dt.datetime | None
    ) -> bool:
        # True when a stop finished but its write failed, and that is still the most
        # recent thing known about the row (issue #3441). Superseded, and tied, the
        # same way as a refusal that is not EXPIRED: the record is made after the
        # intent commit it follows, on the same clock. The drop of the row's
        # Worker (``dropped_at``, the instant it first read disconnected, while it
        # still does) supersedes it too (issue #3963), so only a record made since
        # the drop keeps the short grace: a release of a Worker already gone. The
        # record carries the instant the API read the Worker's answer the write
        # follows (issue #4117), or, after no answer, the instant its write began
        # (issue #3981), so a Worker that drops after that instant, before the
        # write or while it fails, is newer than it. Such a Worker, back within a
        # full grace of the drop, still gets its final snapshot.
        recorded_at = self.unrecorded_stops.recorded_at(server.id)
        if recorded_at is None:
            return False
        since = self._since(server)
        if dropped_at is not None:
            since = max(since, dropped_at)
        return recorded_at >= since

    def _since(self, server: Server) -> dt.datetime:
        # The instant the divergence is measured from: the most recent of
        # observed_at (last Worker report) and updated_at (last intent commit).
        # update_lifecycle refreshes updated_at but NOT observed_at, so a fresh
        # start on a long-stale server would otherwise get zero grace and race the
        # in-flight start (#774).
        return max(server.updated_at, server.observed_at or server.updated_at)

    def _within_grace(
        self, server: Server, now: dt.datetime, grace: int, worker: _WorkerReading
    ) -> bool:
        since = self._since(server)
        # A Worker this process does not see connected may only not have registered
        # with it yet: the first tick runs as the API starts. So the release of such
        # a Worker's row is measured from no earlier than the listener start (issue
        # #3916), and a Worker back within a grace of it still gets the final
        # snapshot or the stop. It is also measured from no earlier than the
        # instant the Worker first read disconnected (issue #3963): the row keeps
        # its old stamp until the teardown's bulk write lands, and that write may
        # fail.
        if server.assigned_worker_id is not None and not worker.connected:
            since = max(since, self.listener_started_at)
        if worker.dropped_at is not None:
            since = max(since, worker.dropped_at)
        return (now - since) < dt.timedelta(seconds=grace)

    def _action_for(self, server: Server) -> str | None:
        """Map a candidate to its reconciling action, or ``None`` to skip."""

        if server.desired_state is DesiredState.RUNNING:
            if server.working_set_torn_worker_id is not None:
                # A Worker holds the working set torn (issue #3204): it refuses
                # the launch, and another would boot the store's copy. Held
                # until a platform admin clears the mark.
                return None
            if server.assigned_worker_id is None:
                return "place_and_start"
            if server.observed_state not in _NOT_RUNNING:
                return None  # already running/starting: not actionable
            if server.crash_not_restarted():
                # Restarting would run the failing install again (issue #3281).
                return None
            if not self.control_plane.is_worker_connected(
                worker_id=server.assigned_worker_id
            ):
                # Disconnected: the reconnect rebuild owns it. A Worker that never
                # reconnects leaves it here until an operator stop releases it
                # (CONFIGURATION.md Section 5.6).
                return None
            return "redispatch_start"
        # desired=stopped: the selection an operator stop of the same row also runs
        # (issue #3491), so the two cannot drift apart.
        return stopped_intent_action(server, self.control_plane)

    async def _run(
        self,
        server: Server,
        action: str,
        now: dt.datetime,
        store: StoreStamp | None,
        worker: _WorkerReading,
    ) -> None:
        _LOG.info(
            "reconciling diverged server %s: desired=%s observed=%s action=%s",
            server.id.value,
            server.desired_state.value,
            server.observed_state.value,
            action,
        )
        try:
            dispatched = await self._dispatch(server, action, store, worker)
        except Exception as exc:  # noqa: BLE001 - never abort the tick
            if (
                action in ("place_and_start", "redispatch_start")
                and isinstance(exc, CommandDispatchError)
                and (
                    exc.reason == WORKER_BUSY_REASON
                    or exc.status is CommandStatus.EXPIRED
                )
            ):
                # The Worker refused the start BUSY: the id is not free yet and this
                # same start will be accepted once it settles. Nothing failed, so the
                # backoff entry is left untouched — neither counted nor cleared — and
                # the next tick retries (issue #3209). An EXPIRED start (or hydrate)
                # is the same case: it waited behind the server's lane past its
                # budget and was not applied, and the next one is accepted once the
                # lane frees (issue #3305).
                _LOG.info(
                    "reconcile action %s refused %s for server %s; retrying next tick",
                    action,
                    "expired" if exc.status is CommandStatus.EXPIRED else "busy",
                    server.id.value,
                )
                return
            if action in (
                "redispatch_stop",
                "clear_stale_assignment",
            ) and isinstance(exc, LifecycleTransitionConflictError):
                # Another stop convergence for the server — an operator stop, which
                # skips the grace this tick waited out — is in flight and holds the
                # per-server exclusion (issue #3491). Its own snapshot outcome
                # decides the release, so this tick neither queues behind it nor
                # counts a failure; the next tick finds the row settled or owed.
                # A release without the final snapshot also refuses so while an
                # upload of the server from its Worker is in flight (issue #4483).
                _LOG.info(
                    "reconcile action %s skipped for server %s: another stop "
                    "convergence, or an upload of the server, is in flight",
                    action,
                    server.id.value,
                )
                return
            if isinstance(exc, FinalSnapshotRefusedError):
                # The Worker refused the final snapshot again, and the row stays
                # held for the next retry (issue #3697); the refusal logged its
                # own WARNING. BUSY clears once the other command or the orphan
                # settles, so it is not counted and retries on the tick, like a
                # busy start. UNAVAILABLE counts: each attempt may spend a graceful
                # stop on a leftover the Worker cannot end.
                if exc.status is not CommandStatus.BUSY:
                    self._record_failure(server.id, now)
                _LOG.info(
                    "reconcile action %s for server %s: the worker refused its "
                    "final snapshot %s; the server stays assigned and is retried",
                    action,
                    server.id.value,
                    exc.status.value,
                )
                return
            if action in ("place_and_start", "redispatch_start") and isinstance(
                exc, (LifecycleTransitionConflictError, InvalidLifecycleTransitionError)
            ):
                # The row moved under the start: a stop intent committed, or the
                # server was placed on another Worker, before the start was sent
                # (issue #3737), a stop withdrew the intent the start was sending
                # (issue #3739), or a concurrent placement won the assignment. A
                # stop can also withdraw the intent after this tick listed the row,
                # so the action's entry guard finds no intent to start (issue
                # #3815). The newer transition owns the row, so nothing failed
                # here: no backoff and no WARNING, and the next tick acts on the
                # row as it now is. A stop-side action refused by its own guard is
                # not covered: it still counts as a failure below.
                _LOG.info(
                    "reconcile action %s skipped for server %s: the server's "
                    "intent or assignment changed before the start was sent",
                    action,
                    server.id.value,
                )
                return
            self._record_failure(server.id, now)
            _LOG.warning(
                "reconcile action %s failed for server %s: %r; backing off",
                action,
                server.id.value,
                exc,
            )
            return
        # Key the crash check off the entity the lifecycle use case RETURNS, not the
        # stale list_reconcilable snapshot in `server`. redispatch_start loads its own
        # entity and, on an INVALID_STATE convergence, records observed=running on THAT
        # copy and returns it (lifecycle.py); the snapshot predates the dispatch and
        # still reads CRASHED. Reading the returned entity is what keeps a server that
        # genuinely converged to running from being miscounted as a crash here.
        if (
            action in ("place_and_start", "redispatch_start")
            and dispatched.observed_state is ObservedState.CRASHED
        ):
            # A start re-dispatched at a server still observed CRASHED is a RETRY of
            # a launch that evidently died: the dispatch succeeds (the Worker
            # launches the container) but the process crashes again, so the row stays
            # reconcilable and the next tick would re-issue at full cadence forever
            # (boot-crash loop, #343). Count it as a failure so consecutive crash
            # restarts back off exponentially like dispatch failures do. The backoff
            # keeps GROWING across crash cycles even though each cycle transits
            # through starting (when the row drops out of list_reconcilable): the
            # entry is not membership-cleaned, only time-expired (_expire_stale), and
            # a flapping server re-arrives long before its expiry instant.
            #
            # Scoped to the START actions (issue #2439): the stop-side release for a
            # (stopped, crashed, assigned) wedge leaves observed=crashed standing —
            # it is the truth about how the process ended, not a failed relaunch —
            # and the action fully succeeded. Counting it here would log a false
            # "crash-looping" WARN and arm a backoff for a completed recovery.
            self._record_failure(server.id, now)
            # A first restart after a single crash is routine recovery, not a loop
            # (issue #3402): only once the backoff entry already counted an earlier
            # failure does the restart read as crash-looping, at WARNING.
            if self._attempts[server.id].failures == 1:
                _LOG.info(
                    "reconcile action %s restarted server %s after a crash; "
                    "backing off",
                    action,
                    server.id.value,
                )
                return
            _LOG.warning(
                "reconcile action %s dispatched for crash-looping server %s; "
                "backing off",
                action,
                server.id.value,
            )
            return
        self._attempts.pop(server.id, None)
        _LOG.info(
            "reconcile action %s succeeded for server %s", action, server.id.value
        )

    async def _dispatch(
        self,
        server: Server,
        action: str,
        store: StoreStamp | None,
        worker: _WorkerReading,
    ) -> Server:
        # Build a FRESH use case per action so each runs on its own unit of work
        # (#871). The real UnitOfWork binds a single mutable session, so two
        # concurrent actions sharing one use case would corrupt each other's
        # session; a per-action UoW also isolates failures (one rolled-back
        # transaction cannot poison another's).
        #
        # Return the lifecycle's freshly-loaded entity so _run reads the post-dispatch
        # observed_state (e.g. running after an INVALID_STATE convergence), not the
        # stale list_reconcilable snapshot.
        if action == "place_and_start":
            return await self.make_start_server().place_and_start(
                community_id=server.community_id, server_id=server.id
            )
        elif action == "redispatch_start":
            # Carry the stamp the grace decision was made from (issue #2482), so
            # redispatch_start's skip-hydrate check cannot see a bumped generation and
            # hydrate under the short held-start grace. ``None`` on the non-held path
            # (the full grace ran); redispatch_start then reads it itself.
            return await self.make_start_server().redispatch_start(
                community_id=server.community_id,
                server_id=server.id,
                store=store,
            )
        elif action == "clear_stale_assignment":
            # Routed on the reading the grace was measured on (issue #3981).
            return await self.make_stop_server().clear_stale_assignment(
                community_id=server.community_id,
                server_id=server.id,
                worker_connected=worker.connected,
            )
        else:  # redispatch_stop
            return await self.make_stop_server().redispatch_stop(
                community_id=server.community_id, server_id=server.id
            )

    def _record_failure(self, server_id: ServerId, now: dt.datetime) -> None:
        previous = self._attempts.get(server_id)
        failures = (previous.failures if previous is not None else 0) + 1
        delay = dt.timedelta(
            seconds=min(
                self.backoff_base_seconds * (2 ** (failures - 1)),
                self.backoff_max_seconds,
            )
        )
        self._attempts[server_id] = _Backoff(
            failures=failures, next_eligible_at=now + delay, delay=delay
        )
