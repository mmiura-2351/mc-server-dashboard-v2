"""Background reconciler for desired/observed divergence and stale intents.

The lifecycle layer commits intent then dispatches, compensating on a failed
dispatch (``lifecycle.py``). Two windows survive that design: (a) a crash between
the commit and the dispatch leaves a durable intent that was never sent; (b) a
compensation failure leaves ``desired=running`` with no assigned Worker. In both,
the operator's intent (``desired_state``) does not match the last Worker-reported
reality (``observed_state``). Each tick finds the diverged servers and replays the
owed intent through the lifecycle use cases.

Divergence matrix (per candidate, after a grace window has lapsed):

- ``desired=running``, assigned Worker connected, observed not in
  ``{starting, running}`` -> re-dispatch the start (hydrate-then-start). No Worker
  driver emits ``restarting``, so a row in that state is treated as not running. A
  ``crashed`` row whose stored reason the next attempt fails the same way is
  skipped (``Server.crash_not_restarted``): it stays crashed until an operator
  starts it again, or until an edit of the row re-arms one restart.
- ``desired=running``, no assigned Worker (compensation-failure orphan) -> run
  the normal placement + dispatch path. Assignment stickiness invariant: once
  ``place_and_start`` has SENT a start command for this server it KEEPS the
  assignment even on a timeout/lost-response failure, so subsequent ticks take the
  ``redispatch_start`` path to the SAME Worker. The reconciler never places a
  started server on a different Worker until a stop's release clears the
  assignment (a Worker disconnect does not clear it); otherwise the Worker's
  per-process double-start guard would not catch a second live instance on another
  Worker. For the same reason it keeps the assignment, sends no start and records
  observed=running when the placed Worker refuses the hydrate ``INVALID_STATE``,
  because it already runs the server; that counts as success, not toward the
  backoff. It also keeps the assignment, and records observed=unknown, when that
  Worker refuses the hydrate ``BUSY``, ``UNAVAILABLE`` or ``EXPIRED``, which leaves
  an instance there possible. The refusal is handled below as any start's is, and
  the next tick past the grace takes ``redispatch_start`` to that same Worker.
- ``desired=stopped`` but observed ``running`` on a connected Worker -> re-dispatch
  the stop. Its final snapshot follows the Worker's answer, and one that fails
  because the Worker's session ended keeps the row: the action fails, and the row
  waits for the Worker.
- ``desired=stopped``, observed ``stopped``, still assigned (a stop whose deferred
  unassign never ran) -> re-drive the final snapshot (if the Worker is connected)
  THEN clear the assignment. The snapshot advances the store generation before a
  cross-worker re-placement can hydrate; a disconnected Worker skips the snapshot
  and clears directly, logged loud. A Worker that drops while the action runs,
  after the tick found it connected, keeps the row: the action fails, and the row
  then waits the disconnected-Worker grace below, from the drop. A final snapshot
  the Worker refuses ``BUSY`` or ``UNAVAILABLE`` keeps the row too, with the
  refusal recorded on it: the action fails, and the next retry takes the short
  grace below, with no bound on the retries.
- ``desired=stopped``, observed ``crashed``, still assigned (the process died on its
  own under a stop intent) -> the same action. The Worker has forgotten the crashed
  instance, so a stop would answer SERVER_NOT_FOUND and reach the same release the
  long way round. ``observed`` stays ``crashed``: it is the truth about how the
  process ended. No further Worker report follows to move the row on.
- ``desired=stopped``, observed ``unknown``, still assigned (a stop interrupted by
  an API restart or a Worker disconnect, or a failed stop whose outcome the Worker
  cannot tell). Connected Worker -> redispatch the stop. Disconnected Worker ->
  clear the assignment (DB-only).
- ``desired=stopped``, observed ``stopping``, still assigned (a stop that failed
  after the Worker emitted ``stopping``; the Worker, which retries a stop it could
  not confirm, has not reported yet how it ended). The same split as ``unknown``: a
  redispatched stop retries the stop for real, and the disconnected leg also
  converges ``observed`` to ``unknown``, so the released row is at rest. Until then
  file, backup, restore and delete are all refused. ``starting`` under a stop intent
  is excluded: that launch settles into ``running``, or into ``stopped`` or
  ``crashed`` when it fails.
- Disconnected Worker -> skip (``desired=running`` side only):
  ``observed=unknown`` is expected while the Worker is gone, and the reconnect
  assignment rebuild owns that case (FR-WRK-4). For a Worker that never
  reconnects nothing re-places the server: an operator stop releases it (the
  ``unknown`` arm above, after the grace or at once on a second stop), and a start
  then places it elsewhere (CONFIGURATION.md Section 5.6). A second stop of a
  server held by a refused final snapshot releases nothing; the grace or the
  release without the snapshot does. The orphan path has no assigned Worker, so
  this skip does not apply to it.

Grace window: a divergence is acted on only once it has persisted past a grace,
measured from the later of the last intent commit (``updated_at``) and the last
Worker report (``observed_at``), so that the normal in-flight path can converge
first. The grace is per action. ``grace_seconds`` is the full one. It outlasts a
hydrating start, so that no second start is sent beside it, a stop's round trip,
so that the same stop is not re-sent while it may still run, and a final
snapshot, so that no assignment is released while one may still upload.

A row whose assigned Worker is not connected is measured from no earlier than the
instant this process's control-plane listener started. The first tick runs as the
API starts, before any Worker has registered with it, so without that floor a
stopped-intent row whose grace lapsed while no API ran would be released without
its final snapshot or its stop, though its Worker is back seconds later.

Such a row is also measured from no earlier than the instant its Worker first
read disconnected: the end of its session, or the lapse of its heartbeats, which
the registry reports before the teardown runs. The teardown's bulk write restamps
the Worker's rows, but until it lands, or when it fails, a row still carries its
stamp from before the drop, and a tick in that window would release it at once
without its final snapshot.

``held_start_grace_seconds``, a short grace: a ``redispatch_start`` whose connected
Worker already holds a fresh-enough working set skips the hydrate, so it is
command-only. It goes to the SAME Worker, whose double-start guard rejects a second
live start, so no duplicate instance can come of it. One case does hydrate under
this grace: the Worker answers the command-only start by refusing it, which proves
that it does not hold the working set, and a corrective replay hydrates. The
backoff below bounds that.

``refused_stop_grace_seconds``, the short grace of the stop side:

- A ``redispatch_stop`` whose PREVIOUS stop dispatch the Worker REFUSED: the answer
  ended that round trip, so nothing is left to wait for
  (``stop_dispatch_refusals.py``). A ``BUSY`` refusal does not count, since another
  command is in flight for the id. A newer intent commit or Worker report
  supersedes the refusal and the full grace returns, but for an ``EXPIRED`` refusal
  on a row still observed ``running``
  (:meth:`RunReconcilerTick._previous_stop_refused`).
- Either stop-side action on a row whose stop FINISHED but whose write failed, or
  whose final snapshot the Worker refused ``BUSY`` or ``UNAVAILABLE``, or whose final
  snapshot a reconnect retired (``unrecorded_stops.py``). The record is made only
  when no stop is in flight and the Worker can send no more of a final snapshot. A
  newer intent commit or Worker report supersedes it,
  with no ``EXPIRED`` exception, and so does a later disconnect of the row's Worker:
  that Worker may be back with the working set, so the row then waits a full grace
  from the drop, after which the disconnected-Worker leg releases it without the
  snapshot. For a row held by a refused snapshot, that is the one release without
  the snapshot that no operator asked for.

A stop divergence with neither record keeps the full grace: the command may never
have been sent, or its response may have been lost. Neither record is persisted, so
after an API restart the full grace applies again.

A ``redispatch_start`` at a row observed ``stopping`` waits at least
``restart_timeout_seconds``, the budget a restart dispatch runs under, whichever
grace it would otherwise take. ``RestartServer`` commits no desired-state change, so
while its stop leg runs, the pre-stop flush and, if that fails, the driver's stop
escalation, the row reads ``desired=running`` / ``observed=stopping``. A start sent
then cannot succeed: on the session the restart arrived on it queues behind the
restart in the server's lane and times out, and on a new session it is refused
``BUSY``. Besides a restart in flight, a restart whose stop could not confirm
termination leaves such a row: the Worker's converger keeps retrying that stop, each
retry re-emits ``stopping``, and the start is refused ``BUSY`` until the orphan
settles into another state. The lapse is permission to retry, not proof that the
Worker finished: its stop runs on its own deadlines, and what keeps the retry safe
is the Worker's lane and its reservation and orphan guards.

Per-server exponential backoff: a failed action is not retried until a growing
window (``backoff_base_seconds`` doubled per consecutive failure, capped at
``backoff_max_seconds``) has lapsed. The backoff state is in memory, so an API
restart forgets it. A successful action clears the entry, except a start
re-dispatched at a server still observed ``crashed``: the dispatch succeeds but the
process may crash again, so it counts as a failure, which damps a boot-crash loop.

A server that stays converged also clears its entry, however it got there.
Otherwise a later, unrelated divergence would start from the old failure count.
Converged means settled, not merely absent or skipped: ``desired=running`` observed
``running`` on its assigned Worker, or ``desired=stopped`` released and at rest. The
entry is forgotten only once consecutive ticks have read the row settled for at
least the window the entry last applied: a server must stay healthy as long as it
was backed off, or one that crashes some time after reaching ``running`` would
restart from the base on every cycle. The run is kept in the entry rather than
derived from ``observed_at``, which every Worker report rewrites, a same-state one
included. A deleted server's entry is dropped on the first tick that finds the row
gone. Every other entry expires by time (:meth:`RunReconcilerTick._expire_stale`).

A start or hydrate the Worker refuses ``BUSY`` is neither a failure nor a success for
this purpose: the entry is left exactly as it was. The id is not free YET, and this
same start will be accepted once it settles, so a backoff would only outlive the
busy spell. The retry cadence is the tick interval. An ``EXPIRED`` start or hydrate
that arrives while the dispatch still waits is treated the same way: not applied,
and accepted on a later tick. An ``UNAVAILABLE`` one counts as a failure: the
Worker's daemon did not answer, or a container a failed start left behind could not
be ended, so nothing says the next attempt succeeds, and each hydrate may spend a
graceful stop on that leftover.

A stop-side action whose final snapshot the Worker refused follows the same rule by
code: ``BUSY`` leaves the entry as it was, and ``UNAVAILABLE`` counts. A stop dispatch
the Worker refuses ``BUSY`` counts: its cadence is the Worker converger's.

Loud structured logs accompany every action and every failure so an operator can
see the reconciler working (NFR-OBS-1). One bad action is logged and left for a
later tick; it never aborts the rest of the tick.

Per-server actions run concurrently with a small cap, so that one slow hydrate or
final snapshot does not delay every other server's convergence. Each action runs
on its OWN unit of work (a fresh use case from a factory), because the real
``UnitOfWork`` binds a single mutable session that two concurrent actions would
corrupt.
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
# running, so a start is owed.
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


# Cap on how many per-server actions dispatch concurrently in one tick: enough that
# one slow action does not block the rest of the fleet, low enough that the
# reconciler does not exhaust the DB connection pool or flood the Workers.
_MAX_CONCURRENT_ACTIONS = 4


@dataclass
class _Backoff:
    failures: int
    next_eligible_at: dt.datetime
    # The window this entry last applied, the first tick of the current unbroken
    # run of ticks that read the row settled, and the last tick that read it
    # settled.
    delay: dt.timedelta
    settled_since: dt.datetime | None = None
    last_settled_at: dt.datetime | None = None


@dataclass(frozen=True)
class _GraceDecision:
    """The grace window for a candidate, plus the store stamp it was decided from.

    ``store`` is set ONLY on the SHORT held-start grace: the stamp that grace was
    granted on is carried into the ``redispatch_start`` dispatch so that use
    case's own skip-hydrate decision is made from the SAME stamp, never a second
    read that a store bump could have advanced between. ``None`` on every other
    path: the stop-side actions, ``place_and_start``, and the full-grace
    ``redispatch_start``.
    """

    grace_seconds: int
    store: StoreStamp | None = None


@dataclass(frozen=True)
class _WorkerReading:
    """One read of a candidate's assigned Worker, shared by its whole decision.

    The registry derives a heartbeat lapse from the wall clock at each read, so
    two reads with no await between them can disagree, and a release routed on a
    disconnected Worker after a grace measured on a connected one would go out at
    once without its final snapshot. The tick therefore reads the Worker once per
    row, and the grace, the finished-stop record and the action's routing all use
    this one reading. ``connected`` is read first: a lapse between the two reads
    then gives a connected Worker with a drop instant, which holds the row, never
    a disconnected one without it, which would release it at once. Both are
    ``False``/``None`` for a row with no Worker.
    """

    connected: bool
    dropped_at: dt.datetime | None


@dataclass
class RunReconcilerTick:
    """One pass of the periodic divergence reconciler.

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
    # itself (:meth:`_mark_gone_workers_unknown`).
    heartbeat_timeout_seconds: int
    backoff_base_seconds: int
    backoff_max_seconds: int
    # When this process's control-plane listener started: the first instant a
    # Worker could register with it.
    listener_started_at: dt.datetime
    _attempts: dict[ServerId, _Backoff] = field(default_factory=dict)

    async def tick(self) -> None:
        now = self.clock.now()
        await self._mark_gone_workers_unknown(now)
        async with self.uow:
            candidates = await self.uow.servers.list_reconcilable()
            # A converged row is never a candidate, so read each server holding a
            # backoff entry that the candidate set left out.
            listed = {server.id for server in candidates}
            tracked = {
                server_id: await self.uow.servers.get_by_id(server_id)
                for server_id in list(self._attempts)
                if server_id not in listed
            }
        self._forgive_settled(tracked, now)
        self._expire_stale(now)
        # Each candidate is a distinct server, so concurrent actions never touch the
        # same one; the only shared state is the ``_attempts`` map, mutated only
        # between awaits on this one event loop, so it needs no lock. With
        # return_exceptions=True, tick() returns only after every action settles:
        # without it, gather would return at the first escaped exception while
        # sibling tasks keep running past the tick.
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
        """Mark a gone Worker's servers unknown when its teardown did not.

        A session's teardown marks its Worker's servers ``unknown``, but its
        write can fail, and after a refused registration it is skipped past
        a bound. Its servers then read their last report, such as ``running``,
        for as long as the Worker stays away. This runs the same write for a
        Worker whose session ended at least ``heartbeat_timeout_seconds`` ago
        with no newer one, so the teardown's own write comes first. A Worker
        whose heartbeats have lapsed still has its session until the watchdog
        ends it.

        The write is stamped with the instant the session ended, which comes
        after every report of that session, so the servers end as the
        teardown's write would have left them: a stopped intent's release
        still waits a full grace from the drop. A report of the Worker's next
        session is stamped later and survives the write, and a repeat of it
        changes nothing.

        A Worker is selected while one of its servers reads a state the write
        changes, neither ``unknown`` nor ``crashed``. A server observed after
        the session's end keeps it selected, although the write leaves that
        server as it is. Since reports and answers are stamped as they are read,
        only a backwards step of the wall clock between that stamp and the
        session's end leaves a server so. Each tick then repeats a write that
        changes nothing. So a mark is logged at INFO only when it changed a
        server's state, and otherwise at DEBUG. A Worker that has not registered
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
        # A candidate or an unsettled row breaks the settled run, so a crash loop
        # whose uptime is shorter than its backoff keeps escalating even when a tick
        # catches it running.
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
        # (``_forgive_settled`` owns both), so the map does not grow without bound.
        # Not by membership: a crash-looping server flaps crashed -> starting ->
        # crashed, and while starting it drops out of list_reconcilable, so "absent
        # now" would erase its backoff every cycle. The slack runs from the later of
        # next_eligible_at and the last settled read, so an entry in a settled run
        # never expires, and neither does one whose run a crash just broke, which
        # would otherwise forgive the history before a full settled window. A
        # flapping server re-arrives well within the slack (backoff_max_seconds) and
        # refreshes next_eligible_at.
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
        # The previous stop's round trip ended with the Worker's refusal, so the
        # retry need not wait for it (see the module docstring).
        if action == "redispatch_stop" and self._previous_stop_refused(server):
            return _GraceDecision(self.refused_stop_grace_seconds)
        # The stop finished, or the process was reported gone, and no final snapshot
        # can still be uploading, so either stop-side action takes the same short
        # grace (``unrecorded_stops.py``).
        if action in (
            "redispatch_stop",
            "clear_stale_assignment",
        ) and self._stop_finished_unrecorded(server, worker.dropped_at):
            return _GraceDecision(self.refused_stop_grace_seconds)
        # A ``redispatch_start`` to a Worker that already holds a fresh-enough
        # working set is command-only, and its double-start guard rejects a second
        # live start, so it takes the short held-start grace. Every other path keeps
        # the full grace.
        if action != "redispatch_start" or server.assigned_worker_id is None:
            return _GraceDecision(self.grace_seconds)
        # ``observed=stopping`` under a running intent is a stop leg the Worker is
        # still driving, a restart's or its converger's retry of one that failed, and
        # a start cannot succeed meanwhile. So it waits at least the restart budget,
        # whichever grace it takes below (see the module docstring).
        floor = (
            self.restart_timeout_seconds
            if server.observed_state is ObservedState.STOPPING
            else 0
        )
        # Read the authoritative stamp ONCE here and carry it in the decision, so
        # that ``redispatch_start``'s own skip-hydrate check is made from this exact
        # stamp: a store bump between two reads would let it HYDRATE under the short
        # grace granted for a command-only start.
        store = await self.store_generation.current_stamp(
            community_id=server.community_id, server_id=server.id
        )
        if self.control_plane.holds_fresh_working_set(
            worker_id=server.assigned_worker_id,
            server_id=server.id,
            store=store,
        ):
            return _GraceDecision(max(self.held_start_grace_seconds, floor), store)
        # The full grace covers a hydrate, so the stamp is not carried:
        # ``redispatch_start`` reads it itself. A possibly-older one could only nudge
        # it toward skipping a hydrate it needs.
        return _GraceDecision(max(self.grace_seconds, floor))

    def _previous_stop_refused(self, server: Server) -> bool:
        # True when the last stop dispatch was refused by the Worker AND that
        # refusal is still the most recent thing known about the row. A fresh intent
        # commit or Worker report supersedes the verdict. A tie counts for the
        # refusal: it is stamped with the instant its answer was read, after the
        # intent commit it answers, on the same clock, so equal instants are that
        # same stop.
        #
        # The one exception: an EXPIRED refusal on a row whose CURRENT observed state
        # is ``running`` is superseded only by a newer intent commit, whatever
        # reports came in between. The Worker answers EXPIRED in time only once the
        # server's lane frees, usually as the command ahead of it reports, so a
        # report lands with the refusal rather than after it. EXPIRED proves the stop
        # was never applied, so "still running" tells nothing new. Reading the
        # current state rather than the reports since is safe: both stop dispatch
        # sites and the clear leg's final snapshot forget the entry first, so a
        # surviving entry means this process has dispatched no stop and no final
        # snapshot for the server since the stop that expired. The grace itself is
        # still measured from the latest report (``_since``).
        #
        # An EXPIRED answer that arrived after the stop timed out counts only on a
        # row observed ``running``, under the rule above. On a row in any other state
        # it never counts, whatever its instant.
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
        # recent thing known about the row. Superseded, and tied, the same way as a
        # refusal that is not EXPIRED. The drop of the row's Worker (``dropped_at``,
        # the instant it first read disconnected, while it still does) supersedes it
        # too, so only a record made since the drop keeps the short grace: a release
        # of a Worker already gone. The record carries the instant the API read the
        # Worker's answer the write follows, or, after no answer, the instant its
        # write began, so a Worker that drops after that instant, before the write or
        # while it fails, is newer than it. Such a Worker, back within a full grace
        # of the drop, still gets its final snapshot.
        recorded_at = self.unrecorded_stops.recorded_at(server.id)
        if recorded_at is None:
            return False
        since = self._since(server)
        if dropped_at is not None:
            since = max(since, dropped_at)
        return recorded_at >= since

    def _since(self, server: Server) -> dt.datetime:
        # The instant the divergence is measured from. update_lifecycle refreshes
        # updated_at but NOT observed_at, so observed_at alone would give a fresh
        # start on a long-stale server no grace, and race the in-flight start.
        return max(server.updated_at, server.observed_at or server.updated_at)

    def _within_grace(
        self, server: Server, now: dt.datetime, grace: int, worker: _WorkerReading
    ) -> bool:
        since = self._since(server)
        # A Worker this process does not see connected may only not have registered
        # with it yet, and the row keeps its old stamp until the teardown's bulk
        # write lands (see the module docstring).
        if server.assigned_worker_id is not None and not worker.connected:
            since = max(since, self.listener_started_at)
        if worker.dropped_at is not None:
            since = max(since, worker.dropped_at)
        return (now - since) < dt.timedelta(seconds=grace)

    def _action_for(self, server: Server) -> str | None:
        """Map a candidate to its reconciling action, or ``None`` to skip."""

        if server.desired_state is DesiredState.RUNNING:
            if server.working_set_torn_worker_id is not None:
                # A Worker holds the working set torn: it refuses the launch, and
                # another would boot the store's copy. Held until a platform admin
                # clears the mark.
                return None
            if server.assigned_worker_id is None:
                return "place_and_start"
            if server.observed_state not in _NOT_RUNNING:
                return None  # already running/starting: not actionable
            if server.crash_not_restarted():
                # Restarting would run the failing install again.
                return None
            if not self.control_plane.is_worker_connected(
                worker_id=server.assigned_worker_id
            ):
                # Disconnected: the reconnect rebuild owns it. A Worker that never
                # reconnects leaves it here until an operator stop releases it
                # (CONFIGURATION.md Section 5.6).
                return None
            return "redispatch_start"
        # desired=stopped: the selection an operator stop of the same row also runs,
        # so the two cannot drift apart.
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
                # Not applied, and this same start will be accepted once the id or
                # the server's lane frees. So the backoff entry is neither counted
                # nor cleared, and the next tick retries.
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
                # Another stop convergence for the server, such as an operator stop,
                # is in flight and holds the per-server exclusion. Its own snapshot
                # outcome decides the release, so this tick neither queues behind it
                # nor counts a failure; the next tick finds the row settled or owed.
                # A release without the final snapshot also refuses so while an
                # upload of the server from its Worker is in flight.
                _LOG.info(
                    "reconcile action %s skipped for server %s: another stop "
                    "convergence, or an upload of the server, is in flight",
                    action,
                    server.id.value,
                )
                return
            if isinstance(exc, FinalSnapshotRefusedError):
                # The Worker refused the final snapshot, and the row stays held for
                # the next retry; the refusal logged its own WARNING. BUSY clears
                # once the other command or the orphan settles, so it is not counted
                # and retries on the tick, like a busy start. UNAVAILABLE counts: each
                # attempt may spend a graceful stop on a leftover the Worker cannot
                # end.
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
                # The row moved under the start: a stop intent committed, the server
                # was placed on another Worker, or a concurrent placement won the
                # assignment. A stop can also withdraw the intent after this tick
                # listed the row, so the action's entry guard finds no intent to
                # start. The newer transition owns the row, so nothing failed here:
                # no backoff and no WARNING, and the next tick acts on the row as it
                # now is. A stop-side action refused by its own guard is not covered:
                # it still counts as a failure below.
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
        # Key the crash check off the entity the use case RETURNS, not the
        # list_reconcilable snapshot in `server`: on an INVALID_STATE convergence
        # redispatch_start records observed=running on its own copy, while the
        # snapshot still reads CRASHED.
        if (
            action in ("place_and_start", "redispatch_start")
            and dispatched.observed_state is ObservedState.CRASHED
        ):
            # The dispatch succeeded, but it is a RETRY of a launch that died, and the
            # process may crash again. Counted as a failure, so consecutive crash
            # restarts back off exponentially like dispatch failures do.
            #
            # Scoped to the START actions: the stop-side release leaves
            # observed=crashed standing as the truth about how the process ended, and
            # that action fully succeeded.
            self._record_failure(server.id, now)
            # A first restart after a single crash is routine recovery, not a loop:
            # only once the backoff entry already counted an earlier failure does the
            # restart read as crash-looping, at WARNING.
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
        # A FRESH use case per action, so each runs on its own unit of work (see the
        # module docstring). Returns the lifecycle's freshly-loaded entity, so _run
        # reads the post-dispatch observed_state.
        if action == "place_and_start":
            return await self.make_start_server().place_and_start(
                community_id=server.community_id, server_id=server.id
            )
        elif action == "redispatch_start":
            # The stamp the grace decision was made from; ``None`` when the full
            # grace ran, and redispatch_start then reads it itself.
            return await self.make_start_server().redispatch_start(
                community_id=server.community_id,
                server_id=server.id,
                store=store,
            )
        elif action == "clear_stale_assignment":
            # Routed on the reading the grace was measured on.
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
