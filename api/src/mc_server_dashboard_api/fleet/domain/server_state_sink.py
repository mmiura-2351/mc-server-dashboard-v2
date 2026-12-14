"""The ``ServerStateSink`` Port: the control plane's write-back into server state.

The control-plane event path observes runtime facts about *servers* — a worker
reports a ``StatusChange``, a worker disconnects, a worker re-registers — that
must be reflected in the authoritative ``server`` records (FR-SRV-4, FR-WRK-4).
The servicer is a fleet adapter and must not reach into the servers domain, so it
depends on this fleet-domain Port; the wiring binds it to a servers-backed
adapter that does the DB writes.

The Port speaks in plain values (worker id string, server id string, observed
state string) so the fleet domain stays free of the servers domain's types; the
adapter translates them at the seam.
"""

from __future__ import annotations

import abc
import datetime as dt


class ServerStateSink(abc.ABC):
    """Port: reconcile authoritative server state from control-plane events."""

    @abc.abstractmethod
    async def record_observed_state(
        self,
        *,
        server_id: str,
        worker_id: str,
        state: str,
        observed_at: dt.datetime,
        detail: str = "",
        reason: str = "",
        emitted_at: dt.datetime | None = None,
        retry: bool = False,
    ) -> bool:
        """Cache the worker-reported observed state for ``server_id`` (FR-SRV-4).

        Returns True when the write was applied, False when it was dropped
        (unknown server, ownership guard, or monotonic guard).

        ``observed_at`` is the instant the API read the report off the stream,
        the stamp the monotonic guard orders the write by (issue #4118). A
        report still being written when the Worker's next session registers, or
        when that session's teardown stamps its write, was read before either,
        so it lands behind the newer session's reports and that write however
        late it lands.

        An applied write is also relayed to subscribed clients as a live
        status event once it is committed (FR-MON-1); a dropped one is not
        (issue #1957). ``detail``, ``reason`` and ``emitted_at`` are the
        report's free text, its crash reason and the Worker's event time: they
        ride that event. The detail and reason of a ``crashed`` report are also
        stored as the server's last crash, until the next report of another
        state (issue #3281); the event time is not stored. Relaying is the
        adapter's job, not the caller's, so that every observed-state write —
        this one, the disconnect below, the API's own convergence writes —
        publishes through one seam, after its commit (issue #3212).

        ``retry`` marks a retry of a report whose earlier attempt failed. It
        carries that attempt's ``observed_at``. That attempt may have committed
        with its answer lost, so a retry that finds the row already at the
        reported state, at that stamp, still publishes the event that attempt
        would have (issue #4062).

        ``worker_id`` is the reporting worker; the adapter applies the write
        only when it is the server's assigned worker, so a stale or misrouted
        report from a worker that no longer owns the server cannot overwrite
        authoritative state (defense-in-depth). When a dropped report says the
        worker runs the server (starting, running or stopping) and the server's
        desired state is stopped, the adapter sends that worker a stop for it,
        at most one in flight per worker and server, and leaves the row as it
        is (issue #3740).
        """

    @abc.abstractmethod
    async def mark_worker_servers_unknown(
        self, *, worker_id: str, observed_at: dt.datetime | None = None
    ) -> None:
        """Set observed=unknown for every server assigned to ``worker_id``.

        Invoked when the worker disconnects: its servers' observed state is no
        longer trustworthy (FR-WRK-4). A ``crashed`` server is the exception and
        keeps its state and stored crash, since the worker had already forgotten
        it (issue #3885); under a stopped intent its ``observed_at`` is stamped
        anew. Each server whose state this changes is relayed to subscribed
        clients as a live status event, once committed.

        The write is stamped with ``observed_at``, or when called if that is
        ``None``, before its first await, and leaves a server observed later
        than that stamp (issue #4092). The teardown calls it with no stamp
        right after finding the worker's session current, so a newer
        session's report is stamped later and survives the write however late
        it lands. The worker's next registration repeats a write that session
        owed with the session's end as the stamp, which comes before every
        report of the registering session (issue #3745). A session still open
        ends at the registration that supersedes it, whose instant is then the
        stamp: that session's teardown writes nothing (issue #4463).
        """

    @abc.abstractmethod
    async def mark_torn_working_sets(
        self, *, worker_id: str, server_ids: list[str]
    ) -> None:
        """Mark each server of ``server_ids`` as held torn by ``worker_id`` (#3204).

        The servers whose working set the Worker reported torn at registration:
        it neither launches such a set nor hydrates over it until an operator
        recovers it, and no start of the server is sent while it is marked. A
        server is marked only when no mark is set, and only when it is
        unassigned or assigned to ``worker_id`` (owner decision Q1): a set left
        on another Worker does not hold a server that runs elsewhere. An id the
        store does not know is skipped. One transaction, whose marks are each
        relayed to subscribed clients as a live status event once committed.
        """

    @abc.abstractmethod
    async def existing_server_ids(self, *, server_ids: list[str]) -> set[str]:
        """Return the subset of ``server_ids`` that still exist in the store.

        Used by the RegisterAck to compute which servers the Worker listed, held
        or with a scratch dir that holds no working set, are no longer known
        (deleted while the scratch was there, issues #924, #3794). The Worker
        reclaims the orphaned scratch for each unknown id.
        """

    @abc.abstractmethod
    async def running_assignment_ids(self, *, worker_id: str) -> dict[str, int]:
        """Return ``worker_id``'s desired=running assignments, id -> declared memory.

        Maps each assigned server id to its declared ``memory_limit_mb`` (#843)
        capped at the operator's ``memory_limit.max_mb`` (issue #5042), that max for
        a server with none of its own (issue #4772), 0 when neither is set. The
        registry resets assignments on (re)registration; the lifecycle layer
        rebuilds them from this authoritative tally so both placement load and
        committed memory are correct after a reconnect (epic #7 reconciliation
        obligation). The ids (not just a count)
        let the registry reconcile against reserved-but-uncommitted placements: a
        reservation whose server is already in this map is dropped (the commit
        landed and is counted here), while one not yet in the map stays pending so
        its confirm still counts (#778).
        """
