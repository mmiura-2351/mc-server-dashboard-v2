"""The ``WorkerRegistry`` Port (ARCHITECTURE.md Section 5.1).

The registry is the API's live record of connected Workers and their liveness
(FR-WRK-2, FR-WRK-4). The gRPC edge feeds it (register on the first message,
heartbeat on each ``Event{Heartbeat}``, disconnect when the stream ends); the
platform-admin read endpoint queries it.

The control plane keeps no cross-stream session state (CONTROL_PLANE.md Section
4.4): each connect is a clean registration that replaces any prior record for
the same ``worker_id``. The registry holds only currently/recently connected
Workers; the authoritative desired state lives elsewhere.
"""

from __future__ import annotations

import abc
import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from mc_server_dashboard_api.fleet.domain.entities import Worker, WorkerStatus
from mc_server_dashboard_api.fleet.domain.placement import PlacementCandidate
from mc_server_dashboard_api.fleet.domain.value_objects import (
    WorkerCapabilities,
    WorkerId,
)

# An opaque per-registration token. Each ``register`` call mints a fresh token
# identifying that Session's record; every per-Session write (``record_heartbeat``,
# ``set_assignment``, ``mark_disconnected``) carries it back so a stale stream's
# write only lands if its Session is still the current one (CONTROL_PLANE.md
# Section 4.4, reconnect race).
SessionToken = int


@dataclass(frozen=True)
class WorkerSnapshot:
    """A read view of a registered Worker with its liveness resolved at read time.

    ``assigned_count`` is the Worker's placement load (FR-WRK-3): its assigned servers
    whose desired state is running.

    It includes in-flight placement reservations, so the read view reports the SAME load
    the placement decision sees. A start that loses its commit race transiently
    inflates the count by one until its reservation is released.
    """

    id: WorkerId
    version: str
    capabilities: WorkerCapabilities
    registered_at: dt.datetime
    last_heartbeat_at: dt.datetime
    status: WorkerStatus
    # Whether an operator has drained the Worker (``Worker.draining``). Unlike
    # ``status``, where liveness wins, it stays true while the Worker is offline.
    drained: bool
    # The instant ``status`` first read OFFLINE, or ``None`` while the Worker is
    # live (``Worker.offline_since``).
    offline_since: dt.datetime | None
    # The instant the Worker's current session ended, as its teardown or the
    # refusal of its registration marked it disconnected, or ``None`` while
    # that session is current: a heartbeat lapse alone does not set it
    # (``Worker.disconnected_at``).
    disconnected_at: dt.datetime | None
    assigned_count: int


class WorkerRegistry(abc.ABC):
    """Port: the live registry of connected Workers and their liveness."""

    @abc.abstractmethod
    def register(
        self, worker: Worker, held_servers: Mapping[str, int] = MappingProxyType({})
    ) -> SessionToken:
        """Add or replace the record for ``worker.id`` (FR-WRK-1).

        Return a fresh :data:`SessionToken` identifying this registration; the
        caller passes it back to :meth:`record_heartbeat`, :meth:`set_assignment`
        and :meth:`mark_disconnected` so a stale Session cannot write over the
        record of a Worker that has since reconnected.

        The registration resets the Worker's committed assignments, so the Worker
        is no placement candidate until :meth:`set_assignment` rebuilds them for
        this Session.

        ``held_servers`` maps each server id whose working set the Worker reported
        it already holds in its persistent scratch to the GENERATION that set is at.
        It is recorded so the lifecycle layer can skip the destructive
        hydrate on a same-worker restart ONLY when the held generation is fresh
        enough (see :meth:`held_generation`). A re-registration REPLACES the prior
        map — the control plane keeps no cross-stream session state (CONTROL_PLANE.md
        Section 4.4) — discarding anything :meth:`record_held_generation` had
        recorded on the prior session in favour of the Worker's own on-disk scan.
        """

    @abc.abstractmethod
    def record_held_generation(
        self, worker_id: WorkerId, server_id: str, generation: int
    ) -> None:
        """Record that ``worker_id`` now holds ``server_id`` at ``generation``.

        The registration map alone says nothing about a server PLACED SINCE the Worker
        registered: :meth:`held_generation` would read ``None`` for it for the whole
        session, so the short held-start grace and the skip-hydrate would not apply.
        Callers refresh the
        entry from an event that advances what the Worker's scratch holds: a successful
        hydrate, and a snapshot publish on which the Worker DECLARED it still holds the
        tree it published.

        The caller owns the ONE invariant this map must never break: ``generation``
        must never be NEWER than the working set the Worker actually holds. An
        understated entry makes a start hydrate when it need not, and the hydrate
        replaces the scratch with the store's copy, so a scratch ahead of the store
        (after a crash, or a stop whose final snapshot failed) loses the play since
        that copy. An overstated one makes the lifecycle SKIP a hydrate it needs and
        boot a stale/absent working set, rolling the world back. So a caller must
        be able to PROVE retention, not merely expect it. Ignored for an
        unknown Worker, and superseded wholesale by the next :meth:`register` (the
        Worker's own on-disk scan always wins over this mirror).
        """

    @abc.abstractmethod
    def forget_held_generation(self, worker_id: WorkerId, server_id: str) -> None:
        """Drop ``worker_id``'s entry for ``server_id``.

        For an event that shows the Worker no longer holds the tree the entry
        named: a successful snapshot on which it declared nothing. Forgetting is
        the safe direction of the invariant :meth:`record_held_generation` states:
        :meth:`held_generation` then reads ``None`` until a hydrate or the next
        :meth:`register` records the server again. Ignored for an unknown Worker or
        server.
        """

    @abc.abstractmethod
    def held_generation(self, worker_id: WorkerId, server_id: str) -> int | None:
        """Return the generation ``worker_id`` reported holding for ``server_id``.

        Answers from the held map, seeded by the Worker's advertisement on its current
        registration and refreshed by
        :meth:`record_held_generation` as hydrates advance what the Worker's scratch
        holds. ``None`` when the Worker does not report
        holding the server
        (an unknown Worker, or one that re-registered without that id because its
        scratch was wiped or GC'd) — the lifecycle layer then hydrates rather than
        booting a server on an empty/absent working set. A held generation of 0
        means "held, but at generation 0" (an unknown / never-recorded generation):
        the lifecycle layer hydrates whenever the store generation is greater (the
        held set is stale), and skips only when the store generation is also 0 — a
        never-snapshotted server, where ``0 >= 0`` keeps the Worker's existing
        working set rather than hydrating an empty published set over it.
        """

    @abc.abstractmethod
    def held_generation_recorded(self, worker_id: WorkerId, server_id: str) -> bool:
        """Whether :meth:`record_held_generation` wrote the held entry.

        True when the entry for ``server_id`` was recorded since ``worker_id`` last
        registered. False for a generation the Worker advertised at registration,
        and for no entry. :meth:`register` resets it with the map.
        """

    @abc.abstractmethod
    def record_heartbeat(
        self, worker_id: WorkerId, session: SessionToken, at: dt.datetime
    ) -> None:
        """Refresh the Worker's liveness to heartbeat time ``at`` (FR-WRK-2).

        Only the Session that is still current for ``worker_id`` may refresh it. A
        superseded Session reads its stream until its watchdog's next poll, and a
        heartbeat it reads then is ignored: it would revive a record the newer
        Session's teardown marked disconnected, moving the drop instant
        (``offline_since``), or hide the newer Session's lapse. A
        heartbeat for an unknown Worker is ignored.
        """

    @abc.abstractmethod
    def mark_disconnected(self, worker_id: WorkerId, session: SessionToken) -> None:
        """Mark the Worker offline because its stream ended (FR-WRK-4).

        Only the Session that is still current for ``worker_id`` may offline it:
        a disconnect whose ``session`` no longer matches the current record is
        ignored, so a stale stream's delayed teardown cannot offline a Worker
        that has reconnected on a newer Session (CONTROL_PLANE.md Section 4.4). A
        disconnect for an unknown Worker is ignored.
        """

    @abc.abstractmethod
    def is_current_session(self, worker_id: WorkerId, session: SessionToken) -> bool:
        """Return whether ``session`` is still the current one for ``worker_id``.

        Lets a stale Session's delayed teardown tell itself apart from the live
        Session after a reconnect, so a teardown side effect that bypasses the
        per-server monotonic guard (the bulk observed=unknown write, FR-WRK-4)
        does not clobber the new Session's state (CONTROL_PLANE.md Section 4.4).
        Returns ``False`` for an unknown Worker.
        """

    @abc.abstractmethod
    def set_draining(self, worker_id: WorkerId, draining: bool) -> bool:
        """Set or clear the Worker's drain flag (FR-WRK-5).

        A draining Worker stays connected and heartbeating but is excluded from
        placement. Clearing it (``draining=False``) makes the Worker eligible
        again. Returns ``True`` if the Worker was found, ``False`` otherwise, so
        the endpoint can map an unknown id to 404.
        """

    @abc.abstractmethod
    def reserve(self, worker_id: WorkerId, server_id: str, memory_mb: int) -> None:
        """Tentatively place ``server_id`` on ``worker_id`` before its commit.

        Placement reserves a slot ATOMICALLY at decision time — in the same
        await-free section that read the candidates' load — so two concurrent
        starts cannot both read the same load/committed memory and both take a
        Worker's last capacity slot. The reservation counts toward placement load
        AND its ``memory_mb`` (0 = unset, not memory-gated) folds into the Worker's
        committed memory, so neither the count cap nor the memory gate is
        oversubscribed by the race. The reservation stands until the lifecycle layer
        either confirms it (:meth:`increment_assignment`, the commit landed) or
        releases it (:meth:`release_reservation`, the placement failed before
        commit). A call for an unknown Worker is ignored.
        """

    @abc.abstractmethod
    def reserved_memory_mb(self, worker_id: WorkerId) -> int:
        """Return the summed declared memory of ``worker_id``'s reservations.

        The adapter's :meth:`candidates_for_placement` folds this into the candidate's
        committed memory so the
        memory gate accounts for in-flight placements. ``0`` for an unknown Worker
        or one with no reservations.
        """

    @abc.abstractmethod
    def committed_memory_mb(self, worker_id: WorkerId) -> int:
        """Return the summed declared memory of ``worker_id``'s committed assignments.

        Tracked registry-side so the memory gate reads committed AND reserved
        memory in the SAME synchronous section as the load count, so no confirm can move
        a server's memory from one to the other between the two reads. ``0`` for an
        unknown
        Worker or one with no committed assignments.
        """

    @abc.abstractmethod
    def assignment_epoch(self, worker_id: WorkerId) -> int:
        """Return the current confirm sequence, to snapshot before a rebuild.

        The reconnect rebuild reads its DB tally one await before calling
        :meth:`set_assignment`; it snapshots this BEFORE that read and passes it back
        as ``snapshot_epoch`` so :meth:`set_assignment` keeps any assignment confirmed
        in the gap rather than overwriting it with the stale tally.
        """

    @abc.abstractmethod
    def release_reservation(self, worker_id: WorkerId, server_id: str) -> None:
        """Drop the reservation for ``server_id`` made by :meth:`reserve`.

        Called when a placement fails BEFORE the lifecycle commit (a lost
        compare-and-set), so the tentatively-held slot is freed without ever
        counting as a committed assignment. A call for an unknown Worker or an
        absent reservation is ignored.
        """

    @abc.abstractmethod
    def increment_assignment(self, worker_id: WorkerId, server_id: str) -> None:
        """Confirm ``server_id``'s reserved slot as a committed assignment.

        Called after the lifecycle commit lands. Converts the reservation made by
        :meth:`reserve` into a committed assignment, carrying its declared memory
        into the committed-memory axis; load is unchanged — the reservation
        already counted it. If no reservation is outstanding for ``server_id``, this
        is a NO-OP: a re-registration between the commit and this call already
        rebuilt the count from the authoritative tally (:meth:`set_assignment`),
        which dropped this reservation because the committed row was in the tally —
        so incrementing again would double-count. A call for an unknown
        Worker is ignored.
        """

    @abc.abstractmethod
    def decrement_assignment(self, worker_id: WorkerId, server_id: str) -> None:
        """Record that ``server_id`` has left the Worker (load--, memory--).

        Drops the committed row for ``server_id`` so both the count and the
        committed-memory axis shed it together. Stamps the decrement with
        the current sequence so :meth:`set_assignment` can detect a stop that fired
        in the rebuild's tally-read window and not resurrect the row from the stale
        tally. Idempotent if the row is already gone (e.g. a reconnect rebuild between
        the desired-state flip and this call already excluded it). A call for an unknown
        Worker is
        ignored.
        """

    @abc.abstractmethod
    def set_assignment(
        self,
        worker_id: WorkerId,
        session: SessionToken,
        assignments: Mapping[str, int],
        snapshot_epoch: int,
    ) -> None:
        """Rebuild the Worker's committed assignments from the authoritative tally.

        Used after a (re)registration reset the assignments: the gRPC session tallies
        the server ids assigned to the Worker with desired state running from
        authoritative storage,
        each mapped to its declared memory in MiB (0 = unset), and writes the
        truth back here so both placement load and committed memory are correct after a
        reconnect.

        ``snapshot_epoch`` is the :meth:`assignment_epoch` value the caller read
        BEFORE it read its DB tally. Any assignment confirmed at or after that epoch
        (a commit+confirm that landed in the gap between the tally read and this call)
        is KEPT rather than overwritten by the stale tally. Symmetrically,
        any row in the tally that was decremented at or after that epoch (a stop that
        fired in the gap) is DROPPED rather than being resurrected by the stale tally.

        Any RESERVED placement whose server is in ``assignments`` is dropped (the
        commit landed and is now counted in the tally, so its pending
        :meth:`increment_assignment` must become a no-op to avoid double-counting),
        while a reservation NOT yet in the tally (its commit not yet visible)
        is kept so its later confirm still counts. A call for an unknown Worker is
        ignored.

        Only the Session that is still current for ``worker_id`` may rebuild. A
        superseded Session's tally can return after the newer Session's rebuild,
        and the newer registration reset the confirm and decrement stamps that the
        epoch guards above rely on, so that tally is ignored.

        The current Session's rebuild makes the Worker a placement candidate again
        (:meth:`candidates_for_placement`).
        """

    @abc.abstractmethod
    def candidates_for_placement(self) -> list[PlacementCandidate]:
        """Return the placement-eligible Workers as :class:`PlacementCandidate`.

        Only ONLINE, non-draining Workers whose current registration has had its
        assignments rebuilt (:meth:`set_assignment`) are included;
        each carries its advertised driver set and capacity plus its current load
        (assigned count) and memory. The pure :func:`place` function applies the filter
        and selection.
        """

    @abc.abstractmethod
    def list_workers(self) -> list[WorkerSnapshot]:
        """Return every registered Worker with its liveness resolved now."""

    @abc.abstractmethod
    def get(self, worker_id: WorkerId) -> WorkerSnapshot | None:
        """Return the Worker's snapshot with liveness resolved now, or ``None``.

        A per-id accessor for liveness checks that would otherwise scan
        :meth:`list_workers`; returns ``None`` for an unknown Worker.
        """
