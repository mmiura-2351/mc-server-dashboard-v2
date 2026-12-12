"""Periodic snapshot scheduler and the on-demand snapshot hook (FR-DATA-5/7).

The API drives snapshot cadence (the Worker self-addresses no Storage; only the
API knows the (community, server) scope). Two surfaces live here:

- :class:`RunSnapshotCadenceTick` — the periodic scheduler's one tick. The edge
  runs it on a loop as a lifespan task (like the gRPC server). Each tick lists
  the desired-running, Worker-assigned servers, and dispatches a SnapshotTrigger
  to those that are due, honouring the per-server interval and a deterministic
  jitter.

- :class:`SnapshotServer` — an on-demand snapshot of one server, an internal use
  case the backup epic (#9) calls (save-all -> snapshot -> archive). No HTTP
  surface is mounted here; the issue keeps the on-demand path minimal.

Due-tracking is **in-memory** on the scheduler (a per-server next-due map), not a
persisted column: DATABASE.md Section 7 carries no last-snapshot timestamp, and
adding one was out of scope. The honest consequence is that a process restart
forgets the schedule, so every running server is re-snapshotted once shortly
after startup (within a jitter window) before settling back into its interval.
That keeps the RPO bounded (FR-DATA-5) at the cost of one extra, idempotent
snapshot per server per restart — an acceptable M1 trade.

A dispatch that fails (a refused trigger, a transport error) is logged and
advances next-due exactly as a successful one does (issue #2485), so the failure
is retried on the server's own interval — still bounding the RPO by the interval
rather than dropping the snapshot. Holding next-due in the past instead retried at
the TICK period, which is the interval floor, so a persistent per-server failure
re-dispatched (and re-WARNed) every 300s for as long as it lasted. The one refusal
that is not a failure at all is the Worker's working_set_absent answer — it holds
nothing for this id, so nothing was lost and it is logged as such (issue #2480).
Nor is it retried: no trigger goes to that server again until the Worker reports
it again (issue #3387), since only a start puts a working set back.

Two skips do not advance next-due, the pre-dispatch connectivity gate and a
Worker not known to hold its server's working set (``awaiting_hydrate``, issues
#3890 and #4024): nothing is dispatched and
nothing is logged there, so retrying them every tick costs nothing, and the
snapshot is taken as soon as the Worker reconnects or the hydrate lands.

A tick takes each Worker's servers in turn, and the Workers side by side (issue
#4798): at most one periodic snapshot is in flight per Worker, and within a tick
a server's snapshot does not wait for the snapshots of another Worker's servers.
The Workers bound the fan-out, so there is no cap like the schedule runner's.
Each Worker's servers run on a unit of work of their own, as each concurrent
schedule run does (issue #1947): a unit of work holds one session at a time.
Every server in a tick is measured against the instant the tick began.

Considering one server is isolated from considering the next (issue #2752): an
exception that no branch below handles is logged with its traceback and advances
that server's next-due like a failed dispatch, rather than aborting the tick and
starving every server behind the offender on its Worker — every tick, since its
next-due never advanced either. The loop-level catch in the adapter stays as the
last resort (issue #1760).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from mc_server_dashboard_api.servers.application.command_dispatch import (
    dispatch_failure,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    is_working_set_absent_refusal,
    record_corrupt_working_set,
)
from mc_server_dashboard_api.servers.application.nothing_held import NothingHeld
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.control_plane import (
    ControlPlane,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidSnapshotIntervalError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.snapshot_cadence import (
    effective_interval_seconds,
    jitter_seconds,
    override_from_config,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ObservedState,
    ServerId,
    WorkerId,
)

_LOG = logging.getLogger(__name__)


async def _clear_final_snapshot_failure(uow: UnitOfWork, server: Server) -> None:
    """Clear the failure ``server`` was read with: its snapshot published (#3977)."""

    if server.final_snapshot_failure is None:
        return
    async with uow:
        await uow.servers.clear_final_snapshot_failure(
            server.id, server.final_snapshot_failure
        )
        await uow.commit()


@dataclass
class RunSnapshotCadenceTick:
    """One pass of the periodic snapshot scheduler (FR-DATA-7).

    The candidate set is DESIRED-running and assigned, with no observed-state
    predicate, and dispatching to a **crashed** member of it is a decision, not an
    oversight (issue #2480). The Worker has dropped the crashed instance from its
    map, so the trigger takes the at-rest branch over the retained working
    directory: it publishes, then GCs the scratch. Capturing that crash-time world
    is the point — under ``desired=running`` this tick is the only periodic path
    that durably captures it. A backup of an unsettled server refuses. The
    reconciler's ``redispatch_start`` reuses the crash-window scratch only while the
    held inventory says it is current, and otherwise hydrates over it (the displaced
    copy is swept on the next publish). A manual stop does take a final snapshot
    (issue #2448), but only if an operator stops the server. So skipping crashed
    servers here could leave their world captured by nothing.

    The scratch GC that follows is an intended consequence, and it is safe: the
    Worker removes the scratch only after the transfer reported success, which
    happens only once the API committed the snapshot (pinned Worker-side by
    ``TestStoppedSnapshotRemovesScratchAfterPublish`` and
    ``TestStoppedSnapshotFailureRetainsScratch``).

    That capture is therefore a one-off (issue #3387). Once it publishes for a row
    observed crashed, or the Worker answers working_set_absent, the server is
    skipped until its row carries a newer Worker report than the one it had then
    (``observed_at`` moved), or a start of it is enqueued. Only a start puts a
    working set back on the scratch, and every start the Worker runs is reported,
    so an unchanged ``observed_at`` means there is still nothing to capture. A
    hydrate whose start is then refused is the one exception, and it is harmless:
    that scratch is a copy of the store. The mark is the process-wide
    ``nothing_held`` record, which a stop's release with the Worker gone also
    reads (issue #4312, ``nothing_held.py``).

    An assigned Worker's scratch is a copy of the store, or newer, only once that
    Worker has hydrated the server or holds a set at least as fresh. A start keeps
    its Worker when the hydrate is refused (issue #3890), and a re-sent start can
    leave it after a hydrate that may have swapped its tree in (issue #4024), so
    that Worker's scratch may be a leftover older than the store. Its row carries
    ``awaiting_hydrate`` until a hydrate lands, and the tick asks that Worker for
    nothing meanwhile.

    Not frozen: it owns the in-memory next-due map mutated across ticks. A single
    instance is reused for the lifetime of the lifespan loop.
    """

    uow: UnitOfWork
    # A fresh unit of work for each Worker's servers, which run beside the
    # other Workers' (issue #4798).
    make_uow: Callable[[], UnitOfWork]
    control_plane: ControlPlane
    clock: Clock
    default_interval_seconds: int
    min_interval_seconds: int
    # Which Worker holds nothing for each server, as of which report (issues
    # #3387, #4312): no trigger is dispatched while the row still carries that
    # same Worker and last report. Process-wide in production, shared with every
    # StartServer, which forgets a server's mark as it enqueues a start, and every
    # StopServer, whose release with the Worker gone reads it. Kept when the
    # server leaves the desired-running set, since that release comes after.
    nothing_held: NothingHeld = field(default_factory=NothingHeld)
    # Per-server next-due instant; absence means "not yet scheduled".
    _next_due: dict[ServerId, dt.datetime] = field(default_factory=dict)

    async def tick(self) -> None:
        now = self.clock.now()
        async with self.uow:
            servers = await self.uow.servers.list_desired_running_assigned()
        live_ids = {server.id for server in servers}
        # Forget servers that are no longer desired-running/assigned so the map
        # does not grow without bound; one that comes back is re-scheduled afresh.
        for stale in self._next_due.keys() - live_ids:
            del self._next_due[stale]
        # One snapshot in flight per Worker, the Workers side by side (issue
        # #4798). The groups share the next-due map and the nothing_held record,
        # each server's entry touched by its own group only, on one event loop.
        by_worker: defaultdict[WorkerId | None, list[Server]] = defaultdict(list)
        for server in servers:
            by_worker[server.assigned_worker_id].append(server)
        # return_exceptions=True keeps the tick waiting for every group even when
        # one raises past its per-server handler. Returning early left the other
        # groups running unawaited, and the next tick could then put a second
        # snapshot on the same Worker. What escaped is logged, as the reconciler
        # does (#871).
        results = await asyncio.gather(
            *(self._consider_in_turn(group, now) for group in by_worker.values()),
            return_exceptions=True,
        )
        for group, result in zip(by_worker.values(), results, strict=True):
            if isinstance(result, Exception):
                _LOG.exception(
                    "periodic snapshot pass failed for servers %s; continuing",
                    ", ".join(str(server.id.value) for server in group),
                    exc_info=result,
                )

    async def _consider_in_turn(self, servers: list[Server], now: dt.datetime) -> None:
        uow = self.make_uow()
        for server in servers:
            try:
                await self._consider(server, uow, now)
            except Exception:  # noqa: BLE001 - one server must not abort the tick
                # An unexpected failure is isolated to its own server (issue
                # #2752): log it with the traceback, advance next-due exactly as a
                # failed dispatch does so the offender is not due again on every
                # tick, and carry on with the servers behind it. CancelledError is
                # not an Exception, so shutdown still ends the loop promptly.
                _LOG.exception(
                    "periodic snapshot failed unexpectedly for server %s; "
                    "will retry on the server's next interval",
                    server.id.value,
                )
                self._schedule_next(server, now)

    async def _consider(
        self, server: Server, uow: UnitOfWork, now: dt.datetime
    ) -> None:
        interval = self._interval_for(server)
        if interval is None:
            return
        due_at = self._next_due.get(server.id)
        if due_at is None:
            # First time we see this server: schedule its first snapshot a jitter
            # offset out so a fleet sharing one interval does not fire in lockstep.
            self._next_due[server.id] = now + dt.timedelta(
                seconds=jitter_seconds(server.id, interval_seconds=interval)
            )
            return
        if now < due_at:
            return
        assert server.assigned_worker_id is not None  # desired-running-assigned
        if self.nothing_held.holds_nothing(
            server.id,
            worker_id=server.assigned_worker_id,
            observed_at=server.observed_at,
        ):
            # The Worker still holds nothing for this id: no report has
            # arrived since it said so, and only a start (which the Worker
            # reports) puts a working set back on its scratch.
            return
        if server.awaiting_hydrate:
            # The Worker's scratch may be older than the store (issue #3890), so
            # capturing it would replace the newer working set. Skip without
            # advancing next-due, so the snapshot follows the hydrate at once.
            return
        if not self.control_plane.is_worker_connected(
            worker_id=server.assigned_worker_id
        ):
            # The assigned Worker is gone; skip without advancing next-due so the
            # snapshot is retried once it reconnects (FR-WRK-4, FR-DATA-5).
            return
        await self._dispatch(server, uow)
        # Reschedule whatever the dispatch answered: a failure is retried on this
        # server's own interval rather than on every tick (issue #2485).
        self._schedule_next(server, now)

    def _schedule_next(self, server: Server, now: dt.datetime) -> None:
        """Make ``server`` due one interval out from ``now``, the pass's start.

        The jitter offsets only the first due instant (``_consider``). Added on
        every cycle, it put each due instant just past the wake that would have
        served it, so every cycle waited one wake more (issue #4797).
        """

        interval = self._interval_for(server)
        if interval is None:
            return
        self._next_due[server.id] = now + dt.timedelta(seconds=interval)

    def _interval_for(self, server: Server) -> int | None:
        try:
            override = override_from_config(
                server.config, floor=self.min_interval_seconds
            )
        except InvalidSnapshotIntervalError:
            # A persisted override below the floor or above the maximum should be
            # impossible (the create and update use cases validate on write), but
            # if one slips in, skip rather than crash the whole tick; log it for an
            # operator to fix. A row written before the maximum existed, or before
            # create validated (issue #4940), is one.
            _LOG.warning(
                "server %s has an invalid snapshot interval override; skipping",
                server.id.value,
            )
            return None
        return effective_interval_seconds(
            override=override,
            default=self.default_interval_seconds,
            floor=self.min_interval_seconds,
        )

    async def _dispatch(self, server: Server, uow: UnitOfWork) -> None:
        """Dispatch one snapshot and classify the answer in the log.

        Every outcome leaves next-due to advance (issue #2485); what differs is how
        the answer reads to an operator. A crashed server takes the Worker's at-rest
        branch here — publish, then scratch GC — which is the intended crash-time
        capture (issue #2480, see the class docstring). Its consequence is that the
        FIRST such tick captures the world and leaves the Worker holding nothing, so
        the server is parked after it until a newer Worker report arrives (issue
        #3387). A working_set_absent refusal (the capture's result was lost, or the
        API restarted and forgot the mark) parks it the same way. That refusal is
        not a failure — there is nothing left to capture until the server starts
        again — so it must not WARN like one.
        """

        assert server.assigned_worker_id is not None
        try:
            outcome = await self.control_plane.snapshot(
                worker_id=server.assigned_worker_id,
                community_id=server.community_id,
                server_id=server.id,
            )
        except WorkerUnavailableError:
            _LOG.warning(
                "periodic snapshot could not reach the Worker for server %s; "
                "will retry on the server's next interval",
                server.id.value,
            )
            return
        if is_working_set_absent_refusal(outcome):
            # Only the pinned working_set_absent phrase may be read this way; the
            # SERVER_NOT_FOUND code alone must not (issue #1790), so any other
            # SERVER_NOT_FOUND still takes the retry branch below.
            self.nothing_held.record(
                server.id,
                worker_id=server.assigned_worker_id,
                observed_at=server.observed_at,
            )
            _LOG.info(
                "periodic snapshot for server %s found no working set to capture: "
                "the Worker holds nothing for this id; not retrying until it runs "
                "again",
                server.id.value,
            )
            return
        if not outcome.success:
            _LOG.warning(
                "periodic snapshot failed for server %s: %s; will retry on the "
                "server's next interval",
                server.id.value,
                outcome.message or outcome.status.value,
            )
            await record_corrupt_working_set(uow, server, outcome)
            return
        await _clear_final_snapshot_failure(uow, server)
        if server.observed_state is ObservedState.CRASHED:
            # The crash-time capture published, and the at-rest branch it took
            # drops the scratch after a publish, so the next trigger would only be
            # refused working_set_absent (issue #3387). A start the reconciler
            # raced in before this capture is reported, which moves observed_at
            # and lifts the mark.
            self.nothing_held.record(
                server.id,
                worker_id=server.assigned_worker_id,
                observed_at=server.observed_at,
            )


@dataclass(frozen=True)
class SnapshotServer:
    """On-demand snapshot of one server (FR-DATA-7, backup epic hook).

    An internal use case the backup epic (#9) calls; no HTTP surface is mounted
    here. Returns the server so a caller can chain on it. Raises
    :class:`ServerNotFoundError` for an unknown / cross-community server and
    :class:`WorkerUnavailableError` / :class:`CommandDispatchError` on a failed
    dispatch — surfaced to the caller rather than swallowed (unlike the periodic
    path, an on-demand snapshot is acted on synchronously).
    """

    uow: UnitOfWork
    control_plane: ControlPlane

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        async with self.uow:
            server = await self.uow.servers.get_by_id(server_id)
            if server is None or server.community_id != community_id:
                raise ServerNotFoundError(str(server_id.value))
            if server.assigned_worker_id is None:
                # No Worker holds the working set; nothing to snapshot.
                raise ServerNotFoundError(str(server_id.value))
            worker_id = server.assigned_worker_id

        outcome = await self.control_plane.snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
        )
        if not outcome.success:
            raise dispatch_failure(
                server_id=server_id, kind="SnapshotServer", outcome=outcome
            )
        await _clear_final_snapshot_failure(self.uow, server)
        return server
