"""Periodic snapshot scheduler and the on-demand snapshot (FR-DATA-5/7).

- :class:`RunSnapshotCadenceTick` is the periodic scheduler's one tick, which a
  lifespan task runs on a loop. Each tick lists the desired-running,
  Worker-assigned servers, and dispatches a snapshot of those that are due.
- :class:`SnapshotServer` is an on-demand snapshot of one server, which the backup
  use cases call.

Due-tracking is in memory (a per-server next-due map), so a process restart
forgets the schedule: every running server is snapshotted once more within a
jitter window after startup before it settles back into its interval.

A dispatch that fails is logged and advances next-due as a successful one does, so
the failure is retried on the server's own interval, not on every tick. The one
refusal that is not a failure is the Worker's working_set_absent answer: it holds
nothing for this id, so nothing was lost. It is not retried until the Worker
reports the server again, since only a start puts a working set back.

A due server is skipped, without advancing its next-due, while its Worker holds
nothing for it (``nothing_held``), is not known to hold its working set
(``awaiting_hydrate``) or is not connected. Nothing is dispatched or logged there,
and the first tick after that ends takes the snapshot.

A tick takes each Worker's servers in turn, and the Workers side by side: at most
one periodic snapshot is in flight per Worker, and within a tick a server's
snapshot does not wait for the snapshots of another Worker's servers. The Workers
bound the fan-out, so there is no cap like the schedule runner's. Each Worker's
servers run on a unit of work of their own, since a unit of work holds one session
at a time. Every server in a tick is measured against the instant the tick began.

An unexpected exception over one server is logged with its traceback and advances
that server's next-due like a failed dispatch, so it neither aborts the tick for
the servers behind it nor recurs on every tick.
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
from mc_server_dashboard_api.servers.application.load_server import load_server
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
from mc_server_dashboard_api.servers.domain.groups import UnpublishedGroupFile
from mc_server_dashboard_api.servers.domain.snapshot_cadence import (
    MAX_OVERRIDE_SECONDS,
    effective_interval_seconds,
    jitter_seconds,
    stored_override,
)
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ObservedState,
    ServerId,
    WorkerId,
)

_LOG = logging.getLogger(__name__)


async def _unpublished_before(
    uow: UnitOfWork, server_id: ServerId, worker_id: WorkerId
) -> list[UnpublishedGroupFile]:
    """The player files ``worker_id``'s set holds, read before a snapshot of it.

    Only the records that name ``worker_id``: its set holds their files as the last
    launch there wrote or kept them. A record that names no Worker stays, as the
    final snapshot's release leaves it. Read before the snapshot is dispatched, so
    each is in the set it captures: a snapshot of a running server takes no
    reservation on the Worker, and a restart can write the files while its body
    still packs the set from before. A launch since records its files again with a
    new token, which the clear then leaves.
    """

    async with uow:
        return [
            record
            for record in await uow.groups.list_unpublished(server_id)
            if record.worker_id == worker_id
        ]


async def _record_published(
    uow: UnitOfWork,
    server: Server,
    worker_id: WorkerId,
    unpublished: list[UnpublishedGroupFile],
) -> None:
    """Record that a snapshot of ``server`` on ``worker_id`` published.

    Clears the failure ``server`` was read with, and the records of the player files
    read before the snapshot (:func:`_unpublished_before`): the store holds them now.

    A record that names ``worker_id`` after that clear was made while the snapshot
    ran: a launch wrote its file into the set, perhaps after the snapshot packed it.
    The store's stamp now names this publish, above the generation the launch
    recorded, though it says nothing of the file, so the record keeps no generation
    until a launch names its Worker again (:meth:`UnpublishedGroupFile.published_in`).
    """

    async with uow:
        if server.final_snapshot_failure is not None:
            await uow.servers.clear_final_snapshot_failure(
                server.id, server.final_snapshot_failure
            )
        await uow.groups.clear_unpublished(server.id, unpublished)
        made_meanwhile = [
            record
            for record in await uow.groups.list_unpublished(server.id)
            if record.worker_id == worker_id and record.generation is not None
        ]
        if made_meanwhile:
            await uow.groups.hold_unpublished(
                server.id, made_meanwhile, worker_id, None
            )
        await uow.commit()


@dataclass
class RunSnapshotCadenceTick:
    """One pass of the periodic snapshot scheduler (FR-DATA-7).

    The candidate set is desired-running and assigned, with no observed-state
    predicate, and a **crashed** server is dispatched to on purpose. The Worker has
    dropped the crashed instance from its map, so the trigger takes the at-rest
    branch over the retained working directory: it publishes, then removes the
    scratch. Under ``desired=running`` this tick is the only periodic path that
    captures the crash-time world. The reconciler's ``redispatch_start`` reuses the
    scratch only while the held inventory says it is current, and otherwise
    hydrates over it. So skipping crashed servers here could leave their world
    captured by nothing.

    Removing the scratch is safe: the Worker does so only after the transfer
    reported success, which happens only once the API committed the snapshot
    (pinned Worker-side by ``TestStoppedSnapshotRemovesScratchAfterPublish`` and
    ``TestStoppedSnapshotFailureRetainsScratch``).

    That capture is a one-off. Once it publishes for a row observed crashed, or
    the Worker answers working_set_absent, the server is skipped until its row
    carries a newer Worker report than the one it had then (``observed_at``
    moved), or a start of it is enqueued. The mark is the process-wide
    ``nothing_held`` record (``nothing_held.py``).

    An assigned Worker's scratch may be a leftover older than the store: a start
    keeps its Worker when the hydrate is refused, and a re-sent start can leave it
    after a hydrate that may have swapped its tree in. The row carries
    ``awaiting_hydrate`` until a hydrate lands, and the tick asks that Worker for
    nothing meanwhile.

    Not frozen: it owns the in-memory next-due map mutated across ticks. A single
    instance is reused for the lifetime of the lifespan loop.
    """

    uow: UnitOfWork
    # A fresh unit of work for each Worker's servers, which run beside the
    # other Workers'.
    make_uow: Callable[[], UnitOfWork]
    control_plane: ControlPlane
    clock: Clock
    default_interval_seconds: int
    min_interval_seconds: int
    # Which Worker holds nothing for each server, as of which report. Process-wide
    # in production, shared with every StartServer, which forgets a server's mark
    # as it enqueues a start, and every StopServer, whose release with the Worker
    # gone reads it. So a mark is kept when the server leaves the desired-running
    # set, since that release comes after.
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
        # The groups share the next-due map and the nothing_held record, each
        # server's entry touched by its own group only, on one event loop.
        by_worker: defaultdict[WorkerId | None, list[Server]] = defaultdict(list)
        for server in servers:
            by_worker[server.assigned_worker_id].append(server)
        # return_exceptions=True keeps the tick waiting for every group even when
        # one raises past its per-server handler. Otherwise the other groups would
        # run on unawaited, and the next tick could put a second snapshot on the
        # same Worker.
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
                # Isolated to its own server; CancelledError is not an Exception,
                # so shutdown still ends the loop promptly.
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
            # A clamp is logged here only, not on every tick.
            override = stored_override(server.config)
            if override is not None and override != interval:
                _LOG.warning(
                    "server %s stores a snapshot interval override of %s s, out of "
                    "the range %s to %s s; it is snapshotted every %s s",
                    server.id.value,
                    override,
                    self.min_interval_seconds,
                    MAX_OVERRIDE_SECONDS,
                    interval,
                )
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
            # The Worker's scratch may be older than the store, so capturing it
            # would replace the newer working set. Skip without advancing next-due,
            # so the snapshot follows the hydrate at once.
            return
        if not self.control_plane.is_worker_connected(
            worker_id=server.assigned_worker_id
        ):
            # The assigned Worker is gone; skip without advancing next-due so the
            # snapshot is retried once it reconnects (FR-WRK-4, FR-DATA-5).
            return
        await self._dispatch(server, uow)
        self._schedule_next(server, now)

    def _schedule_next(self, server: Server, now: dt.datetime) -> None:
        """Make ``server`` due one interval out from ``now``, the pass's start.

        The jitter offsets only the first due instant (``_consider``). Added on
        every cycle, it would put each due instant just past the wake that should
        serve it, so every cycle would wait one wake more.
        """

        interval = self._interval_for(server)
        if interval is None:
            return
        self._next_due[server.id] = now + dt.timedelta(seconds=interval)

    def _interval_for(self, server: Server) -> int | None:
        try:
            override = stored_override(server.config)
        except InvalidSnapshotIntervalError:
            # The create and update use cases validate on write, but a row written
            # before those checks existed may hold an override that is no integer.
            # Skip it rather than fail the tick; log it for an operator to fix.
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

        Every outcome leaves next-due to advance; what differs is how the answer
        reads to an operator. A crashed server takes the Worker's at-rest branch
        here (see the class docstring), so the FIRST such tick captures the world
        and leaves the Worker holding nothing, and the server is parked until a
        newer Worker report arrives. A working_set_absent refusal (the capture's
        result was lost, or the API restarted and forgot the mark) parks it the
        same way. It is not a failure, so it does not WARN like one.
        """

        assert server.assigned_worker_id is not None
        unpublished = await _unpublished_before(
            uow, server.id, server.assigned_worker_id
        )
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
            # Only the working_set_absent phrase may be read this way; any other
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
        await _record_published(uow, server, server.assigned_worker_id, unpublished)
        if server.observed_state is ObservedState.CRASHED:
            # The at-rest branch dropped the scratch after this publish, so the
            # next trigger would only be refused working_set_absent. A start the
            # reconciler raced in before this capture is reported, which moves
            # observed_at and lifts the mark.
            self.nothing_held.record(
                server.id,
                worker_id=server.assigned_worker_id,
                observed_at=server.observed_at,
            )


@dataclass(frozen=True)
class SnapshotServer:
    """On-demand snapshot of one server (FR-DATA-7), which backups call.

    Raises :class:`ServerNotFoundError` for an unknown, cross-community or
    unassigned server, and :class:`WorkerUnavailableError` or
    :class:`CommandDispatchError` on a failed dispatch.
    """

    uow: UnitOfWork
    control_plane: ControlPlane

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> Server:
        async with self.uow:
            server = await load_server(self.uow, community_id, server_id)
            if server.assigned_worker_id is None:
                # No Worker holds the working set; nothing to snapshot.
                raise ServerNotFoundError(str(server_id.value))
            worker_id = server.assigned_worker_id
        unpublished = await _unpublished_before(self.uow, server_id, worker_id)

        outcome = await self.control_plane.snapshot(
            worker_id=worker_id,
            community_id=community_id,
            server_id=server_id,
        )
        if not outcome.success:
            raise dispatch_failure(
                server_id=server_id, kind="SnapshotServer", outcome=outcome
            )
        await _record_published(self.uow, server, worker_id, unpublished)
        return server
