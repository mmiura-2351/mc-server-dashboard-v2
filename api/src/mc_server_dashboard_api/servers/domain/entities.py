"""Entity for the servers context: the :class:`Server` record.

Pure data with its at-rest policy. A ``Server`` is the authoritative record of a
Minecraft server (FR-SRV-3): community-scoped, with a config blob, the desired/observed
state split (FR-SRV-4), and a nullable assigned Worker (FR-WRK-4). The shape mirrors
DATABASE.md Section 7.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from mc_server_dashboard_api.servers.domain.errors import (
    ServerAssignedError,
    ServerError,
    ServerPartlyDeletedError,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    NOT_RESTARTED_CRASH_REASONS,
    CommunityId,
    CrashReason,
    DesiredState,
    FinalSnapshotFailure,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
    WorkingSetCondition,
)


@dataclass
class Server:
    """Row of the ``server`` table (DATABASE.md Section 7).

    ``config`` is the configuration blob (properties, JVM args, snapshot-interval
    override per FR-DATA-7). ``desired_state`` is the source of truth for intent;
    ``observed_state`` + ``observed_at`` are a cache of the last Worker report and
    are never an authority. ``assigned_worker_id`` is null until placement.
    """

    id: ServerId
    community_id: CommunityId
    name: ServerName
    mc_edition: str
    mc_version: str
    server_type: ServerType
    config: dict[str, Any]
    desired_state: DesiredState
    observed_state: ObservedState
    observed_at: dt.datetime | None
    assigned_worker_id: WorkerId | None
    created_at: dt.datetime
    updated_at: dt.datetime
    # The tracked Minecraft game port, assigned at create from the
    # configured range and unique deployment-wide. ``None`` only for a row written
    # outside the API (DATABASE.md Section 7): the create flow always sets it.
    game_port: int | None = None
    # The public Bedrock UDP port, allocated from the dedicated UDP
    # window when the server gets a Geyser plugin that it loads and released on
    # Geyser uninstall or on a backup restore that leaves no Geyser. A port alone
    # does not make the server Bedrock-joinable: a Geyser disabled or made
    # client-only later, and the Bedrock gate turned off, keep it. Unique
    # deployment-wide.
    bedrock_port: int | None = None
    # The relay slug: a DNS-label string unique deployment-wide,
    # auto-generated at create and renameable via the server update PATCH.
    # The create flow always assigns one.
    slug: str = ""
    # The scheduled-backup retention policy: the raw jsonb value
    # (``{"keep_last": N}`` or ``{"daily": D, "weekly": W, "monthly": M}``), or
    # ``None`` when no retention is configured. Kept raw here — like ``config`` —
    # so a malformed persisted value cannot fail every entity load; consumers
    # parse it via ``RetentionPolicy.from_json`` at the use site.
    backup_retention: dict[str, Any] | None = None
    # The last crash's reason and detail as the Worker reported them,
    # stored by the write that records ``crashed`` and cleared by the
    # next write of any other observed state, so both are ``None`` unless the
    # server reads ``crashed``. ``crash_reason`` is ``None`` for an unclassified
    # crash too; ``crash_detail`` is bounded (``bound_status_detail``).
    crash_reason: CrashReason | None = None
    crash_detail: str | None = None
    # Whether the assigned Worker has yet to hydrate the server under this
    # assignment. The repository sets it with a start's placement
    # and clears it with the release; the start clears it once that Worker holds
    # the store's working set, and a ``running`` report clears it too. While it
    # is set, the Worker's scratch may be older than the store, so nothing
    # publishes a snapshot from it.
    awaiting_hydrate: bool = False
    # Why the assigned Worker refused the stop's final snapshot,
    # or ``None``. The repository writes it only while the row is
    # ``desired_state=stopped`` and still assigned to that Worker, and clears it
    # with the assignment, so it is ``None`` on every unassigned row.
    final_snapshot_refusal: FinalSnapshotRefusal | None = None
    # How the final snapshot of the last stop failed, or ``None``.
    # The repository writes it with the release that stop made without the
    # snapshot, and clears it once a snapshot of the server publishes or the
    # server next runs. Nothing else clears it.
    final_snapshot_failure: FinalSnapshotFailure | None = None
    # The snapshot last refused for its working set, or ``None``.
    # The data plane's refused publish writes it, as does a Worker's refusal
    # over corrupt region files, and the next publish that commits clears it.
    # Nothing else writes it.
    working_set_condition: WorkingSetCondition | None = None
    # Whether the server's creation has yet to finish. A create
    # adds the row with it set and clears it once the last write of the
    # working set has returned, so a create seed or import that failed or was
    # interrupted leaves it set, and a start refuses the row.
    creation_incomplete: bool = False
    # Whether a delete of the server got past its working-set prune and the
    # row stayed. The delete commits it before the prune removes
    # anything, and nothing clears it: the retried delete takes the row. While
    # it is set, the server is not quiescent, so no write lands on the working
    # set, and a start refuses the row. The retry then packs nothing new over
    # the ``final.tar.gz`` the first attempt kept.
    deletion_incomplete: bool = False
    # Whether a backup restore of the server has steps left. The restore commits it
    # right before its publish and clears it once its last step is done, so one that
    # failed or was killed in between leaves it set. The next start of the API or of
    # the server finishes the steps, and the server does not start before.
    restore_incomplete: bool = False
    # The Worker a platform admin pinned the server to, or
    # ``None`` for automatic placement. A pinned server is placed only on that
    # Worker. Written only by :meth:`ServerRepository.update_pinned_worker`,
    # while the server is quiescent.
    pinned_worker_id: WorkerId | None = None
    # The Worker that holds the server's working set known to be torn,
    # or ``None``. That Worker neither launches the set nor hydrates
    # over it, and no start of the server is sent while it is set, so the
    # store's copy does not boot elsewhere either. Written by
    # :meth:`ServerRepository.mark_working_set_torn`, cleared only by
    # :meth:`ServerRepository.clear_working_set_torn`, a platform admin's.
    working_set_torn_worker_id: WorkerId | None = None

    def observe(self, state: ObservedState, at: dt.datetime) -> None:
        """Reflect an observed-state write that landed.

        The state and its stamp, the stored last crash the write keeps for
        ``crashed`` and clears for any other state, and the failed final snapshot
        a write of ``running`` clears, so the entity a use case
        returns reads like the row it wrote.
        """

        self.observed_state = state
        self.observed_at = at
        if state is not ObservedState.CRASHED:
            self.crash_reason = None
            self.crash_detail = None
        if state is ObservedState.RUNNING:
            self.final_snapshot_failure = None

    def crash_not_restarted(self) -> bool:
        """Whether the reconciler leaves this crash alone.

        The server is crashed under a running intent (a stopped one is owed no
        restart), the crash's reason is one the next attempt fails the same way
        (:data:`NOT_RESTARTED_CRASH_REASONS`), and it was reported after the
        row's last intent commit or edit (``observed_at > updated_at``).
        ``updated_at`` is bumped by every such write (``update`` and
        ``update_lifecycle``), not by an observed-state report, a release or a
        hold's record: an operator start, and also an edit, a rename, a Geyser
        install or removal or a backup restore that moves the Bedrock port, the
        Bedrock gate-flip sweep, and a restart the Worker then refuses. Each
        such write re-arms one restart, which fails the same way and is reported
        again, so it costs one more attempt, never a loop. The
        start case is what this protects: after a stop and start the row reads
        ``crashed`` with the old reason until the Worker reports the new launch,
        and a start whose answer was lost there is owed a replay.
        """

        return (
            self.desired_state is DesiredState.RUNNING
            and self.observed_state is ObservedState.CRASHED
            and self.crash_reason in NOT_RESTARTED_CRASH_REASONS
            and self.observed_at is not None
            and self.observed_at > self.updated_at
        )

    def is_at_rest(self) -> bool:
        """Return whether the server is fully stopped for edits/deletion.

        At rest means the operator wants it stopped *and* the last observed state
        is one with no live working set to diverge from: ``stopped``,
        ``unknown``, or ``crashed`` (the process died, so there is no live
        working set — strictly safer than ``unknown``, where the Worker may still
        hold a live instance we cannot see). Reads of the store and deletion are gated
        on this (REQUIREMENTS.md Section 6.9); an API-side write to the working set
        gates on :meth:`is_quiescent`, which also wants the server released.

        ``unknown`` has two provenances and the caveat above covers both.
        API-inferred: the owning Worker is gone or the API restarted, so nobody can
        speak for the instance. Worker-asserted: the Worker holds a failed-stop orphan
        and its backend daemon cannot answer whether the container is alive.

        It stays in the at-rest set anyway, because this predicate is not what
        protects the world. The owning Worker's own reservation guard is: while
        it has a failed-stop orphan recorded for the id, that Worker refuses
        start, hydrate, stopped-id snapshot and scratch reclamation for it, so
        nothing can overwrite or capture a possibly-live working set whatever
        this returns. What this gates is API-side reading, editing and deletion
        of the row, and excluding ``unknown`` would wedge those forever for a
        server whose Worker is gone — nothing will ever report a terminal state
        for it.
        """

        return self.desired_state is DesiredState.STOPPED and self.observed_state in (
            ObservedState.STOPPED,
            ObservedState.UNKNOWN,
            ObservedState.CRASHED,
        )

    def is_quiescent(self) -> bool:
        """Return whether no Worker holds the server at rest any more.

        At rest *and* unassigned, and not past a failed delete's prune
        (``deletion_incomplete``): a write there would make a new
        working set that the retried delete packs over the kept
        ``final.tar.gz``. A stop keeps its Worker assigned until the final
        snapshot settles, and that snapshot publishes over the store: the publish guard
        lets the assigned Worker, unless it still awaits a hydrate, through even when an
        API restore or edit was the last to write ``current``. So an API-side write to
        the working set made while the row is at rest but still assigned would be
        overwritten. Every such write gates on this predicate, not on
        :meth:`is_at_rest`, and is refused; reads, which write nothing, may keep the
        latter. A write made once quiescent can still be published over by a later start
        that adopts a live instance from before it, which a start whose own hydrate is
        refused audits as ``server:adopt_instance``.
        """

        return (
            self.assigned_worker_id is None
            and self.is_at_rest()
            and not self.deletion_incomplete
        )

    def not_quiescent_error(self, not_at_rest: type[ServerError]) -> ServerError:
        """The error a write door refuses a server that is not quiescent with.

        :class:`ServerPartlyDeletedError` for a server past a failed
        delete's prune: only the delete's retry is left. Otherwise
        the door's own ``not_at_rest`` error while the server is not at rest, so each
        door answers its own reason; otherwise the server is at rest but still assigned,
        and the refusal is :class:`ServerAssignedError` (409 ``server_assigned``): the
        operator retries once the stop releases it.
        """

        if self.deletion_incomplete:
            return ServerPartlyDeletedError(str(self.id.value))
        if not self.is_at_rest():
            return not_at_rest(str(self.id.value))
        return ServerAssignedError(str(self.id.value))
