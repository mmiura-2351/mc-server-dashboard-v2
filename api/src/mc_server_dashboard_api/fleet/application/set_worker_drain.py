"""The ``SetWorkerDrain`` use case: toggle a Worker's drain flag (FR-WRK-5).

Draining a Worker has two effects that ship together (FR-WRK-5): the Worker is
excluded from placement (the registry flag), AND every server currently assigned
to it is marked ``desired=stopped`` so the operator can take the host down with
its servers gracefully stopped and their final snapshot captured. This use case
only records the *intent*: through the ``AssignedServerStopper`` Port it
compare-and-sets each assigned, desired-running server to ``desired=stopped``
(skipping any already stopped or moved off the Worker), then records the drain
through the
``WorkerDrainStore`` Port so it survives an API restart (issue #3535), then flips
the registry flag. The actual stop is
then driven by the reconciler's existing ``redispatch_stop`` convergence, which
since #849 also takes the post-stop final snapshot (the stop scratch is held for
it since #845) — the HTTP call does not block on the stops completing, and no new
orchestration loop is introduced.

Convergence is ASYNCHRONOUS and needs the Worker connected: the actual stop +
snapshot only happen after the reconciler's grace window (``grace_seconds``,
660s default) plus a reconciler tick, and only while the Worker stays
heartbeating (the reconciler re-sends a stop only to a connected Worker). An
operator following the FR-WRK-5 workflow MUST keep the Worker up until the stops
converge — if the host goes down first and the Worker stays gone, the reconciler
releases each server ``grace_seconds`` after the disconnect with no final
snapshot: the snapshot is skipped, not deferred (CONFIGURATION.md Section 5.6).
If the API restarts meanwhile, the release comes no earlier than the API's start
plus ``grace_seconds`` (issue #3916).
The returned count is the number of servers this call *marked*, not the number
already stopped. Confirm convergence PER SERVER, not by assigned load: the stop
pass drops each marked server's placement load as its commit returns (issue
#3849), so ``GET /workers`` assigned load reaches 0 synchronously, before any
stop runs, and load is not a convergence signal. Instead watch each drain-marked
server reach unassigned, at
``observed=stopped`` (``crashed`` for one that crashed, ``unknown`` when its
Worker went away first) (the admin servers list / per-server detail).

A start racing the drain can leak: a start whose placement chose this Worker
before the flag flipped can commit ``desired=running`` + assignment after the stop
pass listed its targets, leaving a server running on the draining Worker that the
reconciler never acts on (desired matches observed). Since the flag flips only
AFTER those stops commit (see :meth:`__call__`), that window spans the stop
transaction and the drain record's write as well as the placements already in
flight when the call arrived — the deliberate cost of the two sides never
disagreeing on a failed drain. The stops drop their load as they commit, so until
the flag flips a Worker that was full can take such a placement too.
Re-issuing the PUT (idempotent re-drain) catches it either way.

Un-draining (``draining=False``) only re-enables placement: it deletes the drain
record, then clears the flag, and does NOT resurrect ``desired=running`` on the
servers drain stopped. Drain's stops are explicit operator intents (a final
snapshot was taken); restarting them is a deliberate per-server start, not a side
effect of clearing the flag.
Un-draining BEFORE the drained set has converged opens a transient
oversubscription window: drain freed the placement load at flip time, so a
re-enabled Worker can take new placements while its drained instances are still
winding down (until ``redispatch_stop`` converges, ~grace + a tick per server).
This matches the normal stop path's "load = assigned with desired=running"
window (seconds there, minutes here); wait for convergence before un-draining to
avoid it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from mc_server_dashboard_api.fleet.domain.assigned_server_stopper import (
    AssignedServerStopper,
)
from mc_server_dashboard_api.fleet.domain.drain_store import WorkerDrainStore
from mc_server_dashboard_api.fleet.domain.registry import WorkerRegistry
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId


@dataclass
class WorkerDrainLocks:
    """One lock per Worker id, shared by every drain toggle in the process.

    A toggle holds its Worker's lock across the drain record's write, session exit
    included, AND the registry update, so two overlapping toggles cannot apply
    their record changes in one order and their registry changes in the other. In
    process, deliberately: the API is a single instance (REQUIREMENTS.md
    NFR-SCALE-1) and the registry it orders against is in this process anyway.
    """

    _locks: dict[WorkerId, asyncio.Lock] = field(default_factory=dict)

    def for_worker(self, worker_id: WorkerId) -> asyncio.Lock:
        return self._locks.setdefault(worker_id, asyncio.Lock())


@dataclass(frozen=True)
class SetWorkerDrain:
    registry: WorkerRegistry
    stopper: AssignedServerStopper
    drain_store: WorkerDrainStore
    locks: WorkerDrainLocks

    async def __call__(self, *, worker_id: WorkerId, draining: bool) -> int | None:
        """Toggle the drain flag and, on drain, mark assigned servers stopped.

        Returns ``None`` for an unknown Worker id (the caller maps it to 404).
        Otherwise returns the count of servers this call marked ``desired=stopped``
        — always ``0`` when ``draining`` is ``False`` (un-drain flips no server).

        Ordering, on drain: the stops first, THEN the drain record, THEN the flag.
        The stops go through the :class:`AssignedServerStopper` Port and have
        COMMITTED when it returns, with their placement load dropped, so
        recording the drain and flipping the in-memory flag afterwards keeps the
        sides consistent: a failed commit rolls the servers back and leaves the
        Worker exactly as it was, rather than advertising — now or after an API
        restart — a draining Worker whose servers are still ``desired=running``, a
        state nothing converges. The drain record commits before the flag flips, so
        the live view never shows a drain a restart would forget; on un-drain the
        record is deleted before the flag clears, for the same reason. If the
        record write fails, the stops that committed keep their load dropped, and
        the Worker stays undrained.

        Toggles of one Worker run one at a time under its :class:`WorkerDrainLocks`
        lock, so the record and the flag always end at the same toggle's intent.

        The registry lookup is what answers the unknown Worker, so the later
        :meth:`WorkerRegistry.set_draining` needs no second check: a registration is
        replaced on reconnect, never removed.
        """

        if self.registry.get(worker_id) is None:
            return None
        async with self.locks.for_worker(worker_id):
            if not draining:
                await self.drain_store.undrain(worker_id)
                self.registry.set_draining(worker_id, False)
                return 0
            stopped_ids = await self.stopper.stop_assigned(worker_id)
            await self.drain_store.drain(worker_id)
            self.registry.set_draining(worker_id, True)
            return len(stopped_ids)
