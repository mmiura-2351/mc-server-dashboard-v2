"""Persistence Ports for the servers context.

The ``ServerRepository`` interface (ARCHITECTURE.md Section 5.1) the domain
depends on; a concrete async-SQLAlchemy adapter implements it. Lookups return
``None`` when absent rather than raising, so callers decide policy.
"""

from __future__ import annotations

import abc
import datetime as dt
from typing import Any

from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    CrashReason,
    DesiredState,
    FinalSnapshotFailure,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    ServerName,
    WorkerId,
    WorkingSetCondition,
)


class ServerRepository(abc.ABC):
    """Port: persistence for :class:`Server` aggregates."""

    @abc.abstractmethod
    async def add(self, server: Server) -> None:
        """Stage a new server for persistence within the current transaction.

        Nothing is executed here, so nothing is enforced here: the row is staged
        and the create use case flushes nothing between this call and the commit
        (its two pre-reads -- the taken game ports and the taken slugs -- run
        *before* it), so the INSERT is emitted by the unit of work's ``commit`` and
        every constraint the row carries is enforced there.

        A duplicate name raises :class:`ServerNameAlreadyExistsError`
        (``uq_server_community_name``): ``CreateServer`` does not read the name first,
        so this constraint enforces its uniqueness. A racer that took the game port or
        the slug the caller read as free raises :class:`PortAlreadyTakenError`
        (``uq_server_game_port``) or :class:`SlugAlreadyTakenError`
        (``uq_server_slug``). A community deleted between the request's authorization
        gate and this INSERT raises :class:`CommunityNotFoundError`
        (``fk_server_community_id_community``) -- the same not-found that gate answers
        for a community that is gone.
        """

    @abc.abstractmethod
    async def get_by_id(self, server_id: ServerId) -> Server | None:
        """Return the server with ``server_id``, or ``None`` if absent."""

    @abc.abstractmethod
    async def get_by_community_and_name(
        self, community_id: CommunityId, name: ServerName
    ) -> Server | None:
        """Return the server named ``name`` in ``community_id``, or ``None``."""

    @abc.abstractmethod
    async def list_for_community(self, community_id: CommunityId) -> list[Server]:
        """Return all servers in ``community_id``, by name: the ``server:read`` listing.

        A write to a server moves no row of the list, unless it renames the server.
        """

    @abc.abstractmethod
    async def list_game_ports(self) -> set[int]:
        """Return the game ports currently taken across all servers.

        Deployment-wide (not community-scoped): a game port is a deployment
        resource, unique across every server. Used by create and by a port change to
        pick or check a port, and by the availability endpoints. Rows with a NULL port
        hold none and are excluded.
        """

    @abc.abstractmethod
    async def list_bedrock_ports(self) -> set[int]:
        """Return the Bedrock UDP ports currently taken across all servers.

        Deployment-wide, like :meth:`list_game_ports`: a Bedrock port is a
        deployment resource (one public UDP port per server on the relay).
        Used to pick the lowest free in-window port for a server that gets a Geyser it
        loads. A server with none (NULL) is excluded.
        """

    @abc.abstractmethod
    async def list_slugs(self) -> set[str]:
        """Return all slugs currently taken across all servers.

        Deployment-wide (not community-scoped): a slug is unique across every
        server. Used by create to generate a unique slug. Empty slugs (the entity
        default) are excluded.
        """

    @abc.abstractmethod
    async def get_by_slug(self, slug: str) -> "Server | None":
        """Return the server with the given slug, or ``None`` if absent.

        Used by the rename path to detect uniqueness collisions before the DB constraint
        fires, and by the relay's route lookup. Deployment-wide (slugs are globally
        unique).
        """

    @abc.abstractmethod
    async def list_ids_missing_game_port(self) -> list[ServerId]:
        """Return the ids of servers with no tracked game port.

        A row written outside the API can carry ``game_port IS NULL``; it is excluded
        from the deployment-wide taken set (:meth:`list_game_ports`), so auto-assignment
        can hand its real (server.properties-bound) host port to a new server and
        collide. This read powers the startup WARN that lists those rows so an operator
        can backfill them (DEPLOYMENT.md Section 7). Spans all communities — a
        deployment-wide gap, not scoped to one community.
        """

    @abc.abstractmethod
    async def update(self, server: Server) -> None:
        """Persist ``server``'s name, config, slug, both ports and ``updated_at``.

        The config's system JAR keys (``resolved_jar_sha256``,
        ``resolved_jar_source`` and ``delivered_jar_sha256``) are left as the row
        holds them when the write runs, whatever ``server`` carries: a start
        may record ``delivered_jar_sha256`` after an edit read the row.
        """

    @abc.abstractmethod
    async def update_backup_retention(
        self,
        server_id: ServerId,
        retention: dict[str, Any] | None,
        *,
        only_if_unset: bool = False,
    ) -> bool:
        """Set (or clear, with ``None``) a server's backup retention policy.

        A narrow single-column write — deliberately not folded into
        :meth:`update` so a concurrent name/config edit built from a stale
        entity can never clobber the policy. ``retention`` is the canonical
        jsonb shape produced by ``RetentionPolicy.to_json()``; the caller
        validates before writing. A missing id matches no row (a no-op — the
        caller has already loaded the community-checked server).

        With ``only_if_unset`` the write matches the row only while it holds no
        policy, in the same statement, so of two such writes at
        once only one sets it. Returns whether a row was written.
        """

    @abc.abstractmethod
    async def update_pinned_worker(
        self, server_id: ServerId, worker_id: WorkerId | None
    ) -> None:
        """Set a server's pinned Worker, or clear it with ``None``.

        A narrow single-column write, like :meth:`update_backup_retention`, so
        no entity-wide write built from an older read can overwrite it. Not
        announced: the pin is shown only to platform admins, and every
        ``server:read`` holder receives the status frames. A missing id matches
        no row (a no-op).
        """

    @abc.abstractmethod
    async def clear_creation_incomplete(self, server_id: ServerId) -> None:
        """End the server's creation: clear ``creation_incomplete``.

        A create adds the row with it set and calls this once the last write
        of the working set has returned. A narrow single-column write, like
        :meth:`update_backup_retention`, and the only one that clears the
        flag: no entity-wide write touches it, so a write built from an entity
        read before the end cannot set it again. A missing id or a row already
        clear matches nothing (a no-op). Not announced.
        """

    @abc.abstractmethod
    async def mark_deletion_incomplete(self, server_id: ServerId) -> None:
        """Mark the server's delete as past its working-set prune.

        :class:`DeleteServer` commits it before the prune removes anything, so
        a row that survives a failed delete keeps it. A narrow single-column
        write, like :meth:`clear_creation_incomplete`, and the only one that
        writes the flag: no entity-wide write touches it, and nothing clears it,
        since the row goes with the retried delete. A missing id matches no row
        (a no-op). Not announced.
        """

    @abc.abstractmethod
    async def set_restore_incomplete(
        self, server_id: ServerId, incomplete: bool
    ) -> None:
        """Write whether a backup restore of the server has steps left.

        :class:`RestoreBackup` commits it set before its publish and cleared after its
        last step. A narrow single-column write, like
        :meth:`mark_deletion_incomplete`, and the only one that writes the flag: no
        entity-wide write touches it. A missing id matches no row (a no-op). Not
        announced.
        """

    @abc.abstractmethod
    async def lock(self, server_id: ServerId) -> None:
        """Hold the server's row until the transaction ends.

        A backup schedule write takes it before it writes a schedule row, the
        order the server's deletion locks them in, so that two such writes of
        one server read whether an enabled backup schedule remains one after
        the other, and publish in commit order. A start's launch takes it
        before its last read of the row, so a write of the row waits for its
        :meth:`clear_awaiting_hydrate` and :meth:`record_delivered_jar`.
        A missing id locks nothing.
        """

    @abc.abstractmethod
    async def announce_backup_schedule(
        self, server_id: ServerId, enabled: bool
    ) -> None:
        """Announce whether the server has an enabled backup schedule.

        Writes nothing: stages the status event ``{has_enabled_backup_schedule}``
        that the commit publishes. Called by a backup schedule write, under
        :meth:`lock`, with the value the transaction commits.
        """

    @abc.abstractmethod
    async def update_lifecycle(
        self,
        server: Server,
        *,
        expected_from: DesiredState,
        expected_assigned_worker_id: WorkerId | None,
        write_config: bool = False,
    ) -> bool:
        """Compare-and-set a server's lifecycle fields (desired state + Worker).

        Distinct from :meth:`update` (name/config edits): the lifecycle ops set
        ``desired_state``, ``assigned_worker_id`` and ``updated_at`` and must not
        touch the name. Observed state is written separately via
        :meth:`record_observed_state` from the control-plane event path.
        ``config`` is written only with ``write_config``, which a start sets to
        record the JAR it resolved in the same write. Every other
        transition leaves it as the row holds it, so a config edit that committed
        after the caller read the row is kept.

        The write is guarded so two concurrent transitions that both passed the
        in-memory check cannot both apply: the UPDATE matches only while the
        row's ``desired_state`` still equals ``expected_from`` and its
        ``assigned_worker_id`` still equals ``expected_assigned_worker_id``
        (``None`` matches an unassigned row only). Both are the values the caller
        read, so the two columns are written back unchanged unless the transition
        changes them, and never from a stale read. The expected
        assignment has no default, so no caller can leave it out.

        Returns ``True`` when exactly one row was updated, ``False`` when the
        precondition no longer held (a lost race). On ``False`` the caller does
        **not** dispatch, bump the stop-intent count or adjust placement-load
        counts: a start, a stop or a restart raises
        :class:`LifecycleTransitionConflictError`, a drain skips the server, and
        a failed start's revert leaves the row to the write that moved it.

        A write that changes the desired state or the assignment
        is announced to live subscribers as a status event once
        the transaction commits, carrying the fields it changed.

        A write that changes the assignment also sets ``awaiting_hydrate``:
        to ``True`` when it places the server on a Worker, which has not
        hydrated it yet, and to ``False`` when it releases the row. A write that
        keeps the assignment leaves the mark as the row holds it, so one built
        from a stale read cannot restore a mark a hydrate has cleared since.

        A write that changes the assignment also clears
        ``final_snapshot_refusal``, whatever the entity holds, and
        a release's frame carries the cleared value.
        """

    @abc.abstractmethod
    async def record_observed_state(
        self,
        server_id: ServerId,
        observed_state: ObservedState,
        observed_at: dt.datetime,
        *,
        unassign: bool = False,
        expected_worker: WorkerId | None = None,
        detail: str = "",
        reason: CrashReason | None = None,
    ) -> bool:
        """Cache the worker-reported observed state for ``server_id`` (FR-SRV-4).

        A no-op if the server is absent (it may have been deleted while the
        Worker still tracked it).

        ``unassign`` additionally clears ``assigned_worker_id`` in the same write.
        It is set only on a CONFIRMED stop (a graceful stop the Worker reports
        complete, or a SERVER_NOT_FOUND convergence) where no live instance can
        remain: clearing the assignment then lets a later start re-place under
        the unassigned-only CAS. Crash/disconnect paths leave the
        assignment intact (the stickiness invariant), so they do not set it.
        A write that unassigns lands only while the row is still
        ``desired_state=stopped``, as
        :meth:`clear_assignment_after_final_snapshot` does.

        ``expected_worker`` makes the ownership check part of the guarded write:
        when set, the write lands only while the row is STILL
        assigned to that worker (an unassigned row never matches). The
        control-plane sink asserts the reporting worker here so a stop-unassign
        + re-place committing between its snapshot read and this write cannot
        let the stale worker's report overwrite the new
        owner's state. API-driven convergence writers do not assert a worker:
        they converge their own dispatch outcome, not a worker's report.

        A write that lands with ``unassign``, or of ``running``, also clears
        ``awaiting_hydrate``. A release owes no hydrate. A running
        instance's working set is the one its snapshots capture, whatever the
        store holds, so a hydrate is no longer what makes them safe. A write
        that lands with ``unassign`` also clears ``final_snapshot_refusal``;
        any other write keeps it.

        A write that lands with ``running`` also clears ``final_snapshot_failure``:
        the server has started since that snapshot failed. A start
        that fails before the server runs keeps it. The frame of the write carries
        the cleared record.

        ``detail`` and ``reason`` are the report's free text and crash reason.
        A write of ``crashed`` stores them as the server's last crash
        (``crash_detail`` bounded, an empty one stored as ``None``), and a write
        of any other state clears both, as do the two bulk writes below.
        They are stored, kept or cleared together with the state,
        under the same guards.

        Returns ``True`` when the write landed, ``False`` when the monotonic guard
        dropped it (a same-instant or fresher write already stamped the row), the
        ``expected_worker`` ownership condition failed, or the server is absent. A
        convergence caller uses this to keep its returned entity honest: it mutates the
        entity's observed fields only when ``True``, otherwise leaves them as-read so
        the return never claims a write that did not land.

        A write that changes the state is also announced to live subscribers
        as a status event once the transaction commits — by the unit of work,
        not by the caller. The same holds for the two bulk
        writes below. Nothing is announced for a dropped write, a rolled-back
        transaction, or a row already at ``observed_state``, except that an
        ``unassign`` that releases the row announces the release.
        """

    @abc.abstractmethod
    async def clear_assignment_after_final_snapshot(
        self, server_id: ServerId, worker_id: WorkerId, *, retry: bool = False
    ) -> bool:
        """Clear ``assigned_worker_id`` after a confirmed-stop snapshot.

        The graceful/redispatch stop records ``observed=stopped`` first but DELAYS
        the unassign until the final snapshot settles: holding the assignment across
        the snapshot keeps a racing start's unassigned-only compare-and-set
        failing, so an immediate start cannot re-place the server on a DIFFERENT
        worker whose hydrate would pull store generation N while the final (would-be
        N+1) snapshot is still uploading.

        Guarded so it only clears OUR held assignment: the UPDATE matches only when
        the row is still ``desired_state=stopped`` AND ``assigned_worker_id`` still
        equals ``worker_id``. A start cannot have re-placed during the snapshot
        window (its unassigned-only CAS saw the held assignment and 409'd), so
        in practice the guard always matches; it exists to make the late clear a
        no-op rather than a clobber if the row moved out from under us by any other
        path. Returns ``True`` when the assignment was cleared, ``False`` when the
        guard matched no row. A clear is announced to live subscribers as a status
        event once the transaction commits. It clears
        ``awaiting_hydrate`` and ``final_snapshot_refusal``
        with the assignment.

        ``retry`` marks a retry of a release whose earlier attempt failed. That
        attempt may have committed with its answer lost, so the guard then also
        matches a ``desired_state=stopped`` row already unassigned, and the
        release is announced again.
        """

    @abc.abstractmethod
    async def clear_stale_assignment(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        *,
        observed_at: dt.datetime | None,
        observe_unknown_at: dt.datetime | None = None,
    ) -> bool:
        """Clear the assignment of a wedged stop, as it was read.

        The release ``StopServer.clear_stale_assignment`` owes a row it read as
        ``desired_state=stopped``, still assigned, with an at-rest ``observed``.
        Guarded as :meth:`clear_assignment_after_final_snapshot` is (still
        stopped, still assigned to ``worker_id``), and also on ``observed_at``
        still being the one the caller read, ``None`` matching a row never
        observed only. Every observed-state write stamps a fresh ``observed_at``,
        so the row's ``observed_state`` has not moved either: no Worker report
        has landed since the read, a first one included. Returns ``True`` when
        the assignment was cleared, ``False`` when the guard matched no row. A
        clear is announced to live subscribers as a status event once the
        transaction commits. It clears ``awaiting_hydrate``
        and ``final_snapshot_refusal`` with the assignment.

        ``observe_unknown_at`` also writes ``observed_state=unknown`` stamped
        with it, in the same guarded write, for a row read ``stopping``.
        The state rides the release's one status event.
        """

    @abc.abstractmethod
    async def clear_awaiting_hydrate(
        self, server_id: ServerId, worker_id: WorkerId, *, updated_at: dt.datetime
    ) -> bool:
        """Clear ``awaiting_hydrate`` for the placement the caller read.

        A start clears it once the Worker holds the store's working set. The
        write lands only while ``worker_id`` holds the row and its ``updated_at``
        is still the one the caller read when it checked that the placement is
        its own, so a newer placement on the same Worker keeps its mark. The start reads
        the row under :meth:`lock`, so no other write moves that stamp before this one.
        A re-sent start that takes back a mark it set compares a stamp it read without
        the lock. Returns ``True`` when the row changed. Not announced: the mark is the
        API's own bookkeeping, not a state a client reads.
        """

    @abc.abstractmethod
    async def record_delivered_jar(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        key: str,
        *,
        updated_at: dt.datetime,
    ) -> None:
        """Record ``key`` as the JAR on the Worker (``config``).

        A start records it once its hydrate, which carried that JAR, has landed,
        in the transaction of its :meth:`clear_awaiting_hydrate`, and is
        guarded as that is. A narrow write of the one ``config`` key: the caller
        does not hold the lifecycle lock, so writing the whole ``config`` back
        would undo an edit committed since. Not announced.
        """

    @abc.abstractmethod
    async def mark_awaiting_hydrate(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> bool:
        """Set ``awaiting_hydrate`` again while ``worker_id`` holds the row.

        A start sets it when the Worker proves it holds no working set for the
        server after a skipped hydrate. Guarded on the assignment only,
        not on ``updated_at``: an edit committed while the start was on the
        Worker must not leave a refused replay's scratch publishable. A newer
        placement on the same Worker cannot have cleared its own mark by then,
        because its hydrate runs on the Worker's per-server lane behind this
        start, whose answer the caller acts on with this one write.

        A re-sent start sets it too, before it hydrates the Worker it is assigned
        to. Nothing of that start is on the Worker's lane yet, so
        a newer placement's hydrate may have landed and cleared the mark since
        the caller's load: the caller re-reads the row and checks that the intent
        is still its own in the same unit of work. Returns ``True`` when the row
        changed. Not announced.
        """

    @abc.abstractmethod
    async def lock_awaiting_hydrate(self, server_id: ServerId) -> bool:
        """Hold the server's row until the transaction ends; return its mark.

        The mark is ``awaiting_hydrate``. A ``running`` write of
        :meth:`record_observed_state` that lands later in the same transaction
        clears exactly the mark this returns, since no other write can change
        the row in between. ``False`` for a missing id.
        """

    @abc.abstractmethod
    async def set_final_snapshot_refusal(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        refusal: FinalSnapshotRefusal,
        *,
        retry: bool = False,
    ) -> bool:
        """Record how ``worker_id`` refused the stop's final snapshot.

        ``refusal`` is the refusal that keeps the Worker assigned. Nothing here
        clears it: only a release does, with the assignment, and a retry left
        unanswered keeps it. The write lands only while the row is
        ``desired_state=stopped`` and still assigned to ``worker_id``, so it
        never marks a row a release or a start has moved on. Returns ``True``
        when the row changed, which is announced to live subscribers as a status
        event once the transaction commits.

        ``retry`` marks a write whose earlier attempt failed: a retry of a late
        result, or the next refused attempt after a write whose
        COMMIT failed. That attempt may have committed with its
        answer lost, so the same refusal found recorded also counts, under the
        same guard, and is announced again.
        """

    @abc.abstractmethod
    async def record_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        """Record that a stop was released without its final snapshot.

        Called in the transaction of the release it belongs to, once that landed,
        so the two are never apart. The write lands only while the row is
        ``desired_state=stopped`` and unassigned, as the release left it. Returns
        ``True`` when the row took it, which is announced to live subscribers as a
        status event once the transaction commits.
        """

    @abc.abstractmethod
    async def record_held_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        """Record on a held stop that its final snapshot keeps failing.

        ``failure`` names the Worker that holds the row. The write lands only
        while the row is ``desired_state=stopped`` and still assigned to that
        Worker, and it changes the two failure columns alone. Returns ``True``
        when the row took it, which is announced to live subscribers as a
        status event once the transaction commits.
        """

    @abc.abstractmethod
    async def clear_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        """Clear a recorded final-snapshot failure: a snapshot published.

        ``failure`` is the record the caller read before it took the snapshot. The
        write lands only while the row still holds it, so a newer failure is kept.
        Returns ``True`` when the row changed, which is announced to live
        subscribers as a status event once the transaction commits.
        """

    @abc.abstractmethod
    async def set_working_set_condition(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        condition: WorkingSetCondition | None,
    ) -> bool:
        """Record a snapshot refused for its working set, or clear it.

        ``condition`` is what the data plane's or the Worker's refusal said, or
        ``None`` once a publish committed. A narrow write of the condition alone, like
        :meth:`update_backup_retention`, that lands only on the server of
        ``community_id`` and only when the row holds something else, so the same
        refusal repeated by every snapshot writes nothing. Returns ``True`` when
        the row changed, which is announced to live subscribers as a status
        event once the transaction commits.
        """

    @abc.abstractmethod
    async def mark_working_set_torn(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> bool:
        """Record that ``worker_id`` holds the server's working set torn.

        A narrow write of ``working_set_torn_worker_id`` alone. It lands only
        while the row holds no mark, so the Worker named first stays named, and
        only while the row is unassigned or assigned to ``worker_id``: a set
        left on another Worker must not block a server that runs elsewhere. Nothing else
        touches the column but :meth:`clear_working_set_torn`. Returns ``True`` when the
        row took it, which is announced to live subscribers as a status event once the
        transaction commits.
        """

    @abc.abstractmethod
    async def lock_working_set_torn(self, server_id: ServerId) -> WorkerId | None:
        """Hold the server's row until the transaction ends; return its mark.

        The mark is the one :meth:`mark_working_set_torn` writes. A start reads
        it again just before the write that places the server,
        so a mark committed since the start first read the row refuses it, and
        a mark written after this read waits for the start's commit and then
        judges the row the start left. ``None`` for a missing id or an
        unmarked row.
        """

    @abc.abstractmethod
    async def clear_working_set_torn(
        self, community_id: CommunityId, server_id: ServerId
    ) -> bool:
        """Clear the mark :meth:`mark_working_set_torn` wrote.

        A platform admin's, once the torn set is recovered. A narrow write of
        the column alone, on the server of ``community_id``, that leaves the
        working-set condition as it is. Returns ``True`` when the row
        held a mark, which is announced to live subscribers as a status event
        once the transaction commits.
        """

    @abc.abstractmethod
    async def announce_final_snapshot_failure(self, server_id: ServerId) -> None:
        """Announce the final-snapshot failure the row holds, or none.

        Writes nothing. For a retry that finds a release made: the release's
        record, written by the attempt it retries with its answer lost, or by
        another flow, may not have reached live subscribers. Called after that
        release in its transaction, whose write holds the row, so the status
        event carries the record that commits.
        """

    @abc.abstractmethod
    async def mark_worker_servers_unknown(
        self, worker_id: WorkerId, observed_at: dt.datetime
    ) -> int:
        """Set observed=unknown for the servers assigned to ``worker_id`` (FR-WRK-4).

        A ``crashed`` server keeps its state and stored crash: the
        Worker has already forgotten the crashed instance, so the disconnect
        tells nothing new about it. Under a running intent it keeps its
        ``observed_at`` too, which ``Server.crash_not_restarted`` compares;
        under a stopped intent only that column is set to ``observed_at``, so
        its release waits a full grace from the disconnect.

        A server observed later than ``observed_at`` is left as it is, its
        stamp included: that is a report of the Worker's next
        session, made after the disconnect, which this write must not
        overwrite when it lands late. The session's own reports, and the
        writes that converge its answers, carry the instant the API read them,
        so only a backwards step of the wall clock
        between its last read and ``observed_at`` leaves one of them later.

        Returns the number of servers whose state it changed to ``unknown``.
        A server already ``unknown``, or a crashed one under a
        stopped intent, at ``observed_at`` already holds what the write would
        set and is not written again, so a repeat of the write changes nothing.
        """

    @abc.abstractmethod
    async def workers_with_trusted_observed_state(self) -> set[WorkerId]:
        """Return each Worker assigned a server observed neither unknown nor crashed.

        Such a server reads a state :meth:`mark_worker_servers_unknown`
        changes, though the write keeps one observed after the stamp it is
        given as it is. The reconciler makes that write for a Worker whose
        session ended a grace ago, and only for one listed here:
        once its servers all read ``unknown`` or ``crashed``, the write has
        nothing left to change and is not made again on every tick.
        """

    @abc.abstractmethod
    async def reset_unverifiable_observed_states(self, observed_at: dt.datetime) -> int:
        """Invalidate the observed cache for assigned, in-flight servers.

        Set ``observed=unknown`` (with a fresh ``observed_at``) for every server
        that has a non-null ``assigned_worker_id`` and a non-terminal observed
        state (``starting``, ``running``, ``stopping``, ``restarting``). The
        assignment is kept (the stickiness invariant): only the observed-state
        cache is cleared.

        Called once on API startup, before the reconciler loop begins. Observed
        state is a cache of worker reports; after a full-stack restart the API
        never observed the heartbeat lapse, so a row can persist as
        ``(desired=running, observed=running)`` with no live instance — phantom
        running forever, since the reconciler treats ``observed=running`` as
        converged. Resetting it to ``unknown`` makes that state unverifiable until
        a worker re-reports, so the reconciler converges truthfully.

        Terminal/cache-stable observed states (``stopped``, ``crashed``,
        ``unknown``) are already truthful across a restart and are left untouched,
        as are unassigned rows. Returns the number of rows updated.
        """

    @abc.abstractmethod
    async def running_assignment_ids_for_worker(
        self, worker_id: WorkerId, *, max_memory_limit_mb: int | None
    ) -> dict[str, int]:
        """Return ``worker_id``'s desired=running assignments, id -> declared memory.

        Maps each assigned server id to its declared ``memory_limit_mb``
        capped at ``max_memory_limit_mb``, or to that max for a server
        with none of its own, or to 0 when neither is set. The placement tally used to
        rebuild a reconnected Worker's assignments. Returns ids (not just a count) so
        the registry can reconcile the rebuild against reserved-but-uncommitted
        placements and restore committed memory; the count is ``len`` of this mapping.
        """

    @abc.abstractmethod
    async def list_desired_running_assigned(self) -> list[Server]:
        """Return every server with desired=running and an assigned Worker.

        DESIRED state only — there is deliberately no observed-state predicate, so
        a crashed (or otherwise not-yet-running) server is in the result as long as
        the operator wants it running and a Worker holds it. It spans all communities —
        no caller is scoped to one community.

        All three callers REQUIRE the desired-only semantics:

        - The periodic snapshot scheduler's candidate set (FR-DATA-7). Dispatching
          to a crashed member is the decision, not an accident: under a running
          intent it is the only path that durably captures the crash-time world
          (see :class:`RunSnapshotCadenceTick`).
        - Worker drain (FR-WRK-5), which flips ``desired=stopped`` on everything
          assigned to the draining Worker. Skipping crashed rows would leave them
          ``desired=running`` on that Worker, and the reconciler would then restart
          them on the very host being drained.
        - Placement's committed-resource tally, the declared CPU each host
          has promised. Dropping a crashed-but-assigned server would understate the
          host right before the reconciler restarts that server there.
        """

    @abc.abstractmethod
    async def list_observed_running_bedrock(self) -> list[Server]:
        """Return every server observed running with a Bedrock port and a Worker.

        The servers whose Bedrock tunnel is reopened when the relay's
        registration changes. Observed state, unlike
        :meth:`list_desired_running_assigned`: a tunnel is opened only for a
        server its Worker reports running. Spans all communities.
        """

    @abc.abstractmethod
    async def list_all(self) -> list[Server]:
        """Return every server, spanning all communities.

        For the deployment-wide jobs that judge every server's data, whatever its state:
        the JAR-pool GC's references, the integrity sweep and the row-less archive
        reclaim among them.
        """

    @abc.abstractmethod
    async def list_reconcilable(self) -> list[Server]:
        """Return servers whose desired/observed states may have diverged.

        The candidate set the periodic divergence reconciler iterates: servers
        where the operator's intent and the last Worker-reported reality could be
        out of step and an intent re-dispatch may be owed. Seven shapes qualify:

        - ``desired=running`` with an observed state that is neither ``starting``
          nor ``running`` (a start that was never delivered, or a crash that the
          Worker reported);
        - ``desired=running`` with no assigned Worker (a compensation-failure
          orphan: the intent committed but placement never stuck);
        - ``desired=stopped`` with ``observed=running`` (a stop that was never
          delivered);
        - ``desired=stopped``, ``observed=stopped``, still assigned (a stop wedged
          because its deferred unassign never ran);
        - ``desired=stopped``, ``observed=unknown``, still assigned (a stop
          interrupted mid-flight by an API restart or worker disconnect, or a Worker
          reporting ``unknown`` because it holds a failed-stop orphan whose backend
          daemon it cannot reach: nobody can say whether the process is alive, so the
          stop is re-dispatched);
        - ``desired=stopped``, ``observed=crashed``, still assigned (the process died
          on its own under a stop intent; ``crashed`` is terminal, so no further report
          follows);
        - ``desired=stopped``, ``observed=stopping``, still assigned (a stop that
          failed after the Worker emitted ``stopping``; the Worker, which retries a
          stop it could not confirm, has not reported yet how it ended).

        The remaining observed states under a stopped intent are deliberately NOT
        candidates:

        - ``starting``: the Worker's in-flight launch proceeds independently of the
          stop intent and settles into ``running`` (or into ``stopped`` or
          ``crashed`` when it fails), whose report moves the row onto one of the
          arms above. Acting on it would race that launch.
        - ``restarting``: no Worker driver emits it, so no row can reach it.

        Aligned servers (``running``/``starting`` under a running intent, settled
        ``stopped`` under a stopped intent) are excluded so the reconciler's tick
        cost scales with divergence, not fleet size. The grace-window and
        Worker-connectivity decisions are applied by the reconciler use case on the
        returned candidates. Spans all communities — a process-wide background
        task, not scoped to one community.
        """

    @abc.abstractmethod
    async def existing_ids(self, server_ids: list[ServerId]) -> set[ServerId]:
        """Return the subset of ``server_ids`` that still exist in the store.

        Used by the control-plane RegisterAck to compute which held servers the
        Worker advertised are no longer known (deleted while the scratch was live).
        The Worker reclaims the orphaned scratch for each unknown id.
        """

    @abc.abstractmethod
    async def delete(self, server_id: ServerId) -> None:
        """Delete the server row; its resource grants cascade (DATABASE.md Section
        10)."""
