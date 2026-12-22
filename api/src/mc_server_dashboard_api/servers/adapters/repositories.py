"""Async-SQLAlchemy implementation of the ``ServerRepository`` Port.

Works on an ``AsyncSession`` owned by the enclosing ``UnitOfWork``; it stages
rows and runs reads but never commits — commit is the unit of work's job
(DATABASE.md Section 1). Rows are translated to/from the framework-free domain
entity here.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Any, cast

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    and_,
    any_,
    bindparam,
    delete,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mc_server_dashboard_api.fleet.domain.real_time_events import (
    EventStream,
    RealTimeEvent,
    RealTimeEvents,
    ServerSetChange,
    server_set_event,
)
from mc_server_dashboard_api.servers.adapters.integrity import (
    translate_integrity_error,
)
from mc_server_dashboard_api.servers.adapters.models import ServerModel
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.memory_limit import (
    effective_memory_limit_mb,
)
from mc_server_dashboard_api.servers.domain.repositories import ServerRepository
from mc_server_dashboard_api.servers.domain.value_objects import (
    JAR_DELIVERED_CONFIG_FIELD,
    SYSTEM_JAR_CONFIG_FIELDS,
    CommunityId,
    CrashReason,
    DesiredState,
    FinalSnapshotFailure,
    FinalSnapshotRefusal,
    MissingRegionDirectory,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
    WorkingSetCondition,
    WorkingSetConditionReason,
    bound_status_detail,
)


def _to_server(row: ServerModel) -> Server:
    return Server(
        id=ServerId(row.id),
        community_id=CommunityId(row.community_id),
        name=ServerName.stored(row.name),
        mc_edition=row.mc_edition,
        mc_version=row.mc_version,
        server_type=ServerType(row.server_type),
        config=dict(row.config),
        game_port=row.game_port,
        bedrock_port=row.bedrock_port,
        slug=row.slug,
        backup_retention=(
            None if row.backup_retention is None else dict(row.backup_retention)
        ),
        desired_state=DesiredState(row.desired_state),
        observed_state=ObservedState(row.observed_state),
        observed_at=row.observed_at,
        assigned_worker_id=(
            None if row.assigned_worker_id is None else WorkerId(row.assigned_worker_id)
        ),
        created_at=row.created_at,
        updated_at=row.updated_at,
        crash_reason=(
            None if row.crash_reason is None else CrashReason(row.crash_reason)
        ),
        crash_detail=row.crash_detail,
        awaiting_hydrate=row.awaiting_hydrate,
        final_snapshot_refusal=(
            None
            if row.final_snapshot_refusal is None
            else FinalSnapshotRefusal(row.final_snapshot_refusal)
        ),
        final_snapshot_failure=(
            None
            if row.final_snapshot_failure is None
            or row.final_snapshot_failed_worker_id is None
            else FinalSnapshotFailure(
                reason=row.final_snapshot_failure,
                worker_id=WorkerId(row.final_snapshot_failed_worker_id),
            )
        ),
        working_set_condition=_to_working_set_condition(row),
        creation_incomplete=row.creation_incomplete,
        deletion_incomplete=row.deletion_incomplete,
        pinned_worker_id=(
            None if row.pinned_worker_id is None else WorkerId(row.pinned_worker_id)
        ),
        working_set_torn_worker_id=(
            None
            if row.working_set_torn_worker_id is None
            else WorkerId(row.working_set_torn_worker_id)
        ),
    )


def _to_working_set_condition(row: ServerModel) -> WorkingSetCondition | None:
    """The row's working-set condition (issue #900), or ``None``.

    A refusal that named no files, as a corrupt set's does, has no
    ``working_set_missing_regions``.
    """

    if row.working_set_condition is None:
        return None
    reason = WorkingSetConditionReason(row.working_set_condition)
    missing = row.working_set_missing_regions
    if missing is None:
        return WorkingSetCondition(reason=reason)
    return WorkingSetCondition(
        reason=reason,
        affected_count=cast("int", missing["affected_count"]),
        directories=tuple(
            MissingRegionDirectory(
                directory=entry["directory"], missing=tuple(entry["missing"])
            )
            for entry in cast("list[dict[str, Any]]", missing["directories"])
        ),
        truncated=cast("bool", missing["truncated"]),
    )


def _working_set_condition_columns(
    condition: WorkingSetCondition | None,
) -> dict[str, Any]:
    """The two columns of a working-set condition (issue #900): the reason, and
    what the refusal named of the lost region files, if it named any."""

    if condition is None:
        return {"working_set_condition": None, "working_set_missing_regions": None}
    named = condition.to_json()
    return {
        "working_set_condition": named.pop("reason"),
        "working_set_missing_regions": (
            None if condition.directories is None else named
        ),
    }


def _failure_columns(failure: FinalSnapshotFailure | None) -> dict[str, Any]:
    """The two columns of a recorded final-snapshot failure (issue #3977)."""

    return {
        "final_snapshot_failure": None if failure is None else failure.reason,
        "final_snapshot_failed_worker_id": (
            None if failure is None else failure.worker_id.value
        ),
    }


def _failure_payload(failure: FinalSnapshotFailure | None) -> dict[str, object]:
    """What a status frame says of the same record (issue #3977)."""

    return {
        "final_snapshot_failure": None if failure is None else failure.reason,
        "final_snapshot_failed_worker_id": (
            None if failure is None else str(failure.worker_id.value)
        ),
    }


class StatusEventsNotWiredError(RuntimeError):
    """A state write is about to commit with no bus to publish it on.

    An observed-state write, a ``desired_state`` change (issue #3428), a
    change of the assignment (issue #3818), a server's creation or deletion
    (issue #3308), a write of its backup retention policy (issue #4169), the
    end of its creation (issue #4068), or a write of one of its backup
    schedules (issue #4167).

    A programming error at the composition root, not a runtime condition: the
    owner of the commit was built without the real-time event bus, so the
    write would land and leave every connected client on the old state (issue
    #3212). Raised before the commit, so nothing is made durable silently.
    """


def require_status_events_wired(
    repository: SqlAlchemyServerRepository, real_time_events: RealTimeEvents | None
) -> None:
    """Refuse to commit staged status events that nobody could publish.

    Called right before the commit by :func:`commit_and_publish`. An owner that
    writes neither observed nor desired state stages nothing and needs no bus;
    one that does must have been given a bus — a real one with no subscribers
    where none are wanted.
    """

    if real_time_events is None and repository.staged_status_event_count():
        raise StatusEventsNotWiredError(
            "a state write is being committed by a unit of work or state sink "
            "built without the real-time event bus; pass it the bus so the "
            "status frame is published"
        )


async def commit_and_publish(
    commit: Callable[[], Awaitable[None]],
    repository: SqlAlchemyServerRepository,
    real_time_events: RealTimeEvents | None,
) -> None:
    """Run ``commit``, then publish the status events of the writes it made durable.

    The one way a session ``repository`` writes through is committed, by every
    owner of such a commit: the unit of work and the control-plane state sink.
    Publishing after the commit is the ordering the events relay's snapshot
    argument rests on (WEBUI_SPEC.md Section 2.6): a status event still
    buffered when a snapshot is read was committed before the read.
    ``publish`` neither blocks nor awaits a subscriber, so no transaction and
    no caller is held up by it.

    The publish turns of the servers written are held from just before the
    commit until their events are published (issue #3307), so two writes of
    one server publish in commit order, whichever commit returns first. Every
    write that stages a server's event has locked its row (an UPDATE or DELETE
    that matched it, ``FOR UPDATE``, or the ``FOR NO KEY UPDATE`` of
    :meth:`SqlAlchemyServerRepository.lock`; a new row is seen by no other
    writer before its commit), so a later writer of that server stages it, and
    asks for its turn, only after this commit has landed in the database, when
    this committer holds the turn already. One exception is a backup
    schedule write that the server's deletion commits ahead of (issue #4167):
    its lock matches no row, and it stages its ``{has_enabled_backup_schedule}``
    frame anyway. No later writer of that server remains to order it against.
    The community events relay drops the frame when its membership lookup
    finds no row; a socket that cached the server as a member still delivers
    it, and the dashboard answers a frame for a server not in its list with
    one list refetch. Nothing is staged: a plain commit.

    A commit that raises publishes nothing and leaves the events staged, for
    the rollback to discard. :func:`require_status_events_wired` refuses the
    commit first if events were staged with no bus.
    """

    require_status_events_wired(repository, real_time_events)
    server_ids = repository.staged_server_ids()
    if not server_ids:
        await commit()
        return
    assert real_time_events is not None
    async with real_time_events.publish_turn(server_ids):
        await commit()
        for server_id, event in repository.take_staged_status_events():
            real_time_events.publish(server_id=server_id, event=event)


class SqlAlchemyServerRepository(ServerRepository):
    """:class:`ServerRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        # The status events of the observed-state writes, the desired-state
        # and assignment changes, the retention writes (issue #4169), the
        # ends of creations (issue #4068) and the backup schedule writes
        # (issue #4167) this repository has executed and its
        # session has not committed yet, and the server-set events of its
        # creations and deletions (issue #3308), as (server id, event).
        # Whoever commits the session publishes them through
        # :func:`commit_and_publish`; a rollback hands them to nobody (issue
        # #3212).
        self._staged_status_events: list[tuple[str, RealTimeEvent]] = []

    async def add(self, server: Server) -> None:
        self._session.add(
            ServerModel(
                id=server.id.value,
                community_id=server.community_id.value,
                name=server.name.value,
                mc_edition=server.mc_edition,
                mc_version=server.mc_version,
                server_type=server.server_type.value,
                config=server.config,
                game_port=server.game_port,
                bedrock_port=server.bedrock_port,
                slug=server.slug,
                backup_retention=server.backup_retention,
                desired_state=server.desired_state.value,
                observed_state=server.observed_state.value,
                observed_at=server.observed_at,
                assigned_worker_id=(
                    None
                    if server.assigned_worker_id is None
                    else server.assigned_worker_id.value
                ),
                created_at=server.created_at,
                updated_at=server.updated_at,
                crash_reason=(
                    None if server.crash_reason is None else server.crash_reason.value
                ),
                crash_detail=server.crash_detail,
                awaiting_hydrate=server.awaiting_hydrate,
                final_snapshot_refusal=(
                    None
                    if server.final_snapshot_refusal is None
                    else server.final_snapshot_refusal.value
                ),
                **_failure_columns(server.final_snapshot_failure),
                **_working_set_condition_columns(server.working_set_condition),
                creation_incomplete=server.creation_incomplete,
            )
        )
        # The community stream's frame for the new server, published by whoever
        # commits the session (issue #3308).
        self._staged_status_events.append(
            (
                str(server.id.value),
                server_set_event(
                    change=ServerSetChange.CREATED,
                    community_id=str(server.community_id.value),
                ),
            )
        )

    async def get_by_id(self, server_id: ServerId) -> Server | None:
        row = await self._session.get(ServerModel, server_id.value)
        return _to_server(row) if row is not None else None

    async def get_by_community_and_name(
        self, community_id: CommunityId, name: ServerName
    ) -> Server | None:
        stmt = select(ServerModel).where(
            ServerModel.community_id == community_id.value,
            ServerModel.name == name.value,
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_server(row) if row is not None else None

    async def list_for_community(self, community_id: CommunityId) -> list[Server]:
        stmt = select(ServerModel).where(ServerModel.community_id == community_id.value)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_server(row) for row in rows]

    async def list_game_ports(self) -> set[int]:
        stmt = select(ServerModel.game_port).where(ServerModel.game_port.is_not(None))
        rows = (await self._session.execute(stmt)).scalars().all()
        return {port for port in rows if port is not None}

    async def list_bedrock_ports(self) -> set[int]:
        stmt = select(ServerModel.bedrock_port).where(
            ServerModel.bedrock_port.is_not(None)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return {port for port in rows if port is not None}

    async def list_ids_missing_game_port(self) -> list[ServerId]:
        stmt = select(ServerModel.id).where(ServerModel.game_port.is_(None))
        rows = (await self._session.execute(stmt)).scalars().all()
        return [ServerId(row) for row in rows]

    async def update(self, server: Server) -> None:
        stmt = (
            update(ServerModel)
            .where(ServerModel.id == server.id.value)
            .values(
                name=server.name.value,
                # The system JAR keys are left as the row holds them when this
                # runs (issue #4801): a start records its delivered JAR outside
                # the edit's lock, between its read and this write. A key the row
                # lacks reads SQL NULL, which ``jsonb_strip_nulls`` drops; the
                # keys hold strings only, so it drops nothing else.
                config=literal(
                    {
                        key: value
                        for key, value in server.config.items()
                        if key not in SYSTEM_JAR_CONFIG_FIELDS
                    },
                    JSONB,
                ).op("||")(
                    func.jsonb_strip_nulls(
                        func.jsonb_build_object(
                            *(
                                part
                                for key in sorted(SYSTEM_JAR_CONFIG_FIELDS)
                                for part in (key, ServerModel.config.op("->")(key))
                            )
                        )
                    )
                ),
                # Persist the (possibly changed) game port (issue #311); a no-op
                # write for name/config-only edits that leave it unchanged. The
                # deployment-wide UNIQUE(game_port) backstops a concurrent racer.
                game_port=server.game_port,
                # Persist the (possibly allocated/released) Bedrock port (issue
                # #1541); a no-op write when unchanged. UNIQUE(bedrock_port)
                # backstops a concurrent racer.
                bedrock_port=server.bedrock_port,
                # Persist the (possibly renamed) slug (issue #955); a no-op write
                # for non-slug edits. The deployment-wide UNIQUE(slug) backstops.
                slug=server.slug,
                updated_at=server.updated_at,
            )
        )
        try:
            await self._session.execute(stmt)
        except IntegrityError as exc:
            # An UPDATE violates its unique backstop at execute time, inside the
            # transaction (unlike a staged INSERT, which flushes at commit), so
            # the constraint -> domain-error translation must run here for a
            # concurrent racer to surface typed (409) rather than as a raw 500.
            # The enclosing UnitOfWork rolls the transaction back on exit.
            translate_integrity_error(exc)
            raise

    async def update_backup_retention(
        self,
        server_id: ServerId,
        retention: dict[str, Any] | None,
        *,
        only_if_unset: bool = False,
    ) -> bool:
        # A narrow single-column write (issue #1841): the retention policy is
        # deliberately not part of update() so a concurrent name/config edit
        # built from a stale entity can never clobber it. A missing id matches
        # no row — a harmless no-op.
        stmt = (
            update(ServerModel)
            .where(ServerModel.id == server_id.value)
            .values(backup_retention=retention)
        )
        if only_if_unset:
            # No policy is a SQL NULL or a JSON null: the JSONB column binds
            # None as JSON null, so the rows the API wrote hold that (#4168).
            stmt = stmt.where(
                func.coalesce(func.jsonb_typeof(ServerModel.backup_retention), "null")
                == "null"
            )
        result = await self._session.execute(stmt)
        written = cast("CursorResult[Any]", result).rowcount == 1
        # The frame that tells live subscribers the policy (issue #4169),
        # published by whoever commits the session. Every write announces it,
        # one that rewrites the policy the row holds too: the frame is an
        # idempotent set.
        if written:
            self._staged_status_events.append(
                (
                    str(server_id.value),
                    RealTimeEvent(
                        stream=EventStream.STATUS,
                        payload={"backup_retention": retention},
                    ),
                )
            )
        return written

    async def update_pinned_worker(
        self, server_id: ServerId, worker_id: WorkerId | None
    ) -> None:
        # A narrow single-column write, as update_backup_retention is, and
        # staging no status frame (issue #4096).
        await self._session.execute(
            update(ServerModel)
            .where(ServerModel.id == server_id.value)
            .values(pinned_worker_id=None if worker_id is None else worker_id.value)
        )

    async def clear_creation_incomplete(self, server_id: ServerId) -> None:
        # A narrow single-column write, as update_backup_retention is, so no
        # entity's other fields ride on it. Guarded on the flag, so a row whose
        # creation already ended is not written again.
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.creation_incomplete.is_(True),
            )
            .values(creation_incomplete=False)
        )
        result = await self._session.execute(stmt)
        # The frame that tells live subscribers the creation ended (issue
        # #4068), published by whoever commits the session: a list read during
        # the creation showed the flag set.
        if cast("CursorResult[Any]", result).rowcount == 1:
            self._staged_status_events.append(
                (
                    str(server_id.value),
                    RealTimeEvent(
                        stream=EventStream.STATUS,
                        payload={"creation_incomplete": False},
                    ),
                )
            )

    async def mark_deletion_incomplete(self, server_id: ServerId) -> None:
        # A narrow single-column write, as clear_creation_incomplete is, so no
        # entity's other fields ride on it, staging no status frame.
        await self._session.execute(
            update(ServerModel)
            .where(ServerModel.id == server_id.value)
            .values(deletion_incomplete=True)
        )

    async def lock(self, server_id: ServerId) -> None:
        # FOR NO KEY UPDATE: the lock a row UPDATE takes, so the inserts that
        # reference the row (whose foreign keys take KEY SHARE) do not wait.
        await self._session.execute(
            select(ServerModel.id)
            .where(ServerModel.id == server_id.value)
            .with_for_update(key_share=True)
        )

    async def announce_backup_schedule(
        self, server_id: ServerId, enabled: bool
    ) -> None:
        self._staged_status_events.append(
            (
                str(server_id.value),
                RealTimeEvent(
                    stream=EventStream.STATUS,
                    payload={"has_enabled_backup_schedule": enabled},
                ),
            )
        )

    async def list_slugs(self) -> set[str]:
        stmt = select(ServerModel.slug).where(ServerModel.slug != "")
        rows = (await self._session.execute(stmt)).scalars().all()
        return set(rows)

    async def get_by_slug(self, slug: str) -> Server | None:
        stmt = select(ServerModel).where(ServerModel.slug == slug)
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        return _to_server(row) if row is not None else None

    async def update_lifecycle(
        self,
        server: Server,
        *,
        expected_from: DesiredState,
        expected_assigned_worker_id: WorkerId | None,
        write_config: bool = False,
    ) -> bool:
        # Compare-and-set: the WHERE clause carries the desired state and the
        # assignment the caller read, so a concurrent transition that already
        # moved either matches no row and returns rowcount 0 (the lost-race
        # signal). IS NOT DISTINCT FROM lets an expected NULL (a start, which
        # requires that nothing has placed the server yet) match only NULL
        # (issue #3792).
        values: dict[str, Any] = {
            "desired_state": server.desired_state.value,
            "assigned_worker_id": (
                None
                if server.assigned_worker_id is None
                else server.assigned_worker_id.value
            ),
            "updated_at": server.updated_at,
        }
        if write_config:
            # A start's resolved-JAR reference (issue #118) lands atomically with
            # its flip. No other transition owns the config: writing back the one
            # it read would undo an edit committed since (issue #3792).
            values["config"] = server.config
        if server.assigned_worker_id != expected_assigned_worker_id:
            # A placement owes the Worker its hydrate, and a release owes nothing
            # (issue #3890). Written only where the assignment changes, so a
            # transition built from a stale read cannot restore a mark a hydrate
            # has cleared since.
            values["awaiting_hydrate"] = server.assigned_worker_id is not None
            # A refusal is about the assignment it was answered under (#4054).
            values["final_snapshot_refusal"] = None
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server.id.value,
                ServerModel.desired_state == expected_from.value,
                ServerModel.assigned_worker_id.is_not_distinct_from(
                    None
                    if expected_assigned_worker_id is None
                    else expected_assigned_worker_id.value
                ),
            )
            .values(**values)
        )
        result = await self._session.execute(stmt)
        # An UPDATE returns a CursorResult, whose rowcount is the matched count;
        # the compare-and-set matched a row iff it equals 1 (the lost race is 0).
        applied = cast("CursorResult[Any]", result).rowcount == 1
        # The one place ``desired_state`` changes (issue #3428), and where a
        # start places a server and a failed one is undone (issue #3818): stage
        # the frame that tells live subscribers what changed, published by
        # whoever commits the session, like an observed-state write's. The
        # compare-and-set matched ``expected_*``, so they are the row's values
        # before the write. A write that changes neither (a restart) has
        # nothing to announce.
        payload: dict[str, object] = {}
        if server.desired_state is not expected_from:
            payload["desired_state"] = server.desired_state.value
        if server.assigned_worker_id != expected_assigned_worker_id:
            payload["assigned_worker_id"] = (
                None
                if server.assigned_worker_id is None
                else str(server.assigned_worker_id.value)
            )
            if server.assigned_worker_id is None:
                payload["final_snapshot_refusal"] = None
        if applied and payload:
            self._staged_status_events.append(
                (
                    str(server.id.value),
                    RealTimeEvent(stream=EventStream.STATUS, payload=payload),
                )
            )
        return applied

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
        emitted_at: dt.datetime | None = None,
        retry: bool = False,
    ) -> bool:
        values: dict[str, Any] = {}
        # On a CONFIRMED stop, clear the assignment in the same write so a later
        # start can re-place under the unassigned-only CAS (issue #206).
        if unassign:
            values["assigned_worker_id"] = None
            values["final_snapshot_refusal"] = None
        # A release owes no hydrate, and a running instance's working set is the
        # one its snapshots will capture, whatever the store holds (issue #3890).
        # A report is stamped as it reaches the API, so one residue is accepted (r2
        # review, question 3): the Worker's event channel outlives a session, and a
        # ``running`` queued while it was disconnected, for an instance that has
        # ended since, is delivered after the reconnect, ahead of its terminal
        # event. It clears the mark of a placement on that Worker only if the
        # placement commits between the registration and the drain of that
        # queue, a window of milliseconds.
        if unassign or observed_state is ObservedState.RUNNING:
            values["awaiting_hydrate"] = False
        # The server has started since that snapshot failed (issue #3977).
        if observed_state is ObservedState.RUNNING:
            values |= _failure_columns(None)
        # Monotonic guard (issue #216): drop a write stamped no later than the row's
        # current observed_at, so a stale convergence write (stop SERVER_NOT_FOUND,
        # redispatch_start INVALID_STATE) cannot clobber a fresher StatusChange that
        # already landed. All observed-state writers stamp the API clock: a Worker
        # report with the instant the API read it (issue #4118), a convergence of
        # the Worker's answer with the instant the API read that answer (issue
        # #4117), a kept placement's ``unknown`` with the placement's own stamp
        # (issue #3890), a disconnect's bulk ``unknown`` with the session's end,
        # and any other write as it is made. A never-observed row has observed_at
        # IS NULL and must still accept its first write. Strict ``<`` (not ``<=``)
        # is right here: observed_at is timestamptz with microsecond resolution and
        # every writer uses the same API clock, so equal timestamps mean a genuine
        # same-instant duplicate that is safe to drop. A retry is the exception: it
        # carries its first attempt's stamp, and that attempt may have committed
        # with its answer lost (issue #4062), so a row at that very stamp holds the
        # attempt's own write, which the retry makes again. The guard and the
        # unassign live in one UPDATE, so a stale write's unassign decision is
        # dropped atomically with the state write.
        conditions = [
            ServerModel.id == server_id.value,
            or_(
                ServerModel.observed_at.is_(None),
                ServerModel.observed_at <= observed_at
                if retry
                else ServerModel.observed_at < observed_at,
            ),
        ]
        # Ownership condition (issue #1708), mirroring
        # clear_assignment_after_final_snapshot's guard: when the caller asserts
        # the reporting worker, the write lands only while that worker is STILL
        # the assigned one — an unassigned row never matches. This closes the
        # sink's read-then-write race (a reassignment committing between its
        # ownership snapshot and this UPDATE) atomically, where the snapshot
        # check alone cannot.
        if expected_worker is not None:
            conditions.append(ServerModel.assigned_worker_id == expected_worker.value)
        # An unassign is a release, which needs a stopped intent (issue #3766), as
        # clear_assignment_after_final_snapshot's guard does.
        if unassign:
            conditions.append(ServerModel.desired_state == DesiredState.STOPPED.value)
        written = await self._write_observed_state(
            conditions,
            observed_state,
            observed_at,
            values,
            detail=detail,
            reason=reason,
            emitted_at=emitted_at,
            retry=retry,
        )
        # Report whether the guard accepted the write (one row written) so a
        # convergence caller can keep its returned entity honest (issue #292):
        # when the guard drops the write (0 rows; a same-instant or fresher write
        # already landed) the caller must not optimistically mutate the entity.
        return written == 1

    async def _write_observed_state(
        self,
        conditions: list[ColumnElement[bool]],
        observed_state: ObservedState,
        observed_at: dt.datetime,
        values: dict[str, Any] | None = None,
        *,
        detail: str = "",
        reason: CrashReason | None = None,
        emitted_at: dt.datetime | None = None,
        retry: bool = False,
    ) -> int:
        """Write ``observed_state`` to the rows matching ``conditions``; stage frames.

        The one place the column is updated (issue #3212), so that every change
        of it reaches live subscribers: each written row whose state changed
        stages a status event, published by whoever commits the session
        (:func:`commit_and_publish`). ``values`` are further columns set in
        the same UPDATE; a release among them (``assigned_worker_id``) rides the
        row's frame too (issue #3818), with the refusal it clears (issue #4054),
        and so does a failed final snapshot it clears (issue #3977).
        Returns the number of rows written.

        The rows are locked and read first because the previous state and
        assignment decide whether there is anything to announce, and an UPDATE
        cannot return them.
        ``FOR UPDATE`` re-evaluates ``conditions`` against the latest committed
        row version once the lock is granted, so the guards a caller passes are
        as atomic as they were inside a single UPDATE, and the row cannot move
        between the read and the write.

        A row already at ``observed_state`` stages no state unless the write
        carries a ``detail`` or ``reason``: the frame would tell a subscriber
        nothing it does not hold. That keeps the bulk invalidations quiet for
        rows they do not change, while a Worker report that explains itself is
        always relayed. A release of such a row stages the release alone: the
        assignment and the refusal it clears. A ``retry`` stages the state
        anyway (issue #4062): the attempt it retries may have committed with its
        answer lost, so the row's state may be that attempt's, whose frame no
        subscriber received. For the same reason it stages the failed final
        snapshot it clears even when the row holds none (issue #4314).

        The same UPDATE stores the last crash (issue #3281): ``reason`` and
        ``detail`` when ``observed_state`` is ``crashed``, NULL for every other
        state, so the stored crash never outlives the state it explains and is
        written or kept under exactly the guards the state is. ``detail`` is
        bounded once (:func:`bound_status_detail`) for both the column and the
        frame, so a page loaded later reads what a live one was told.
        """

        detail = bound_status_detail(detail)
        crashed = observed_state is ObservedState.CRASHED

        locked = (
            await self._session.execute(
                select(
                    ServerModel.id,
                    ServerModel.observed_state,
                    ServerModel.assigned_worker_id,
                    ServerModel.final_snapshot_failure,
                )
                .where(*conditions)
                # One lock order for every caller, so two bulk writes over
                # overlapping servers cannot deadlock on each other's rows.
                .order_by(ServerModel.id)
                .with_for_update()
            )
        ).all()
        if not locked:
            return 0
        await self._session.execute(
            update(ServerModel)
            .where(ServerModel.id.in_([row.id for row in locked]))
            .values(
                observed_state=observed_state.value,
                observed_at=observed_at,
                crash_reason=None if not crashed or reason is None else reason.value,
                crash_detail=detail if crashed and detail else None,
                **(values or {}),
            )
        )
        for row in locked:
            payload: dict[str, object] = {}
            if row.observed_state != observed_state.value or detail or reason or retry:
                payload |= {
                    "state": observed_state.value,
                    "detail": detail,
                    "reason": "" if reason is None else reason.value,
                }
            # The only assignment a caller sets here is a release (``unassign``),
            # which changes the row only if a Worker was assigned.
            released = "assigned_worker_id" in (values or {})
            if released and row.assigned_worker_id is not None:
                payload["assigned_worker_id"] = None
                payload["final_snapshot_refusal"] = None
            if "final_snapshot_failure" in (values or {}) and (
                row.final_snapshot_failure is not None or retry
            ):
                payload |= _failure_payload(None)
            if not payload:
                continue
            self._staged_status_events.append(
                (
                    str(row.id),
                    RealTimeEvent(
                        stream=EventStream.STATUS,
                        payload=payload,
                        emitted_at=emitted_at,
                    ),
                )
            )
        return len(locked)

    def take_staged_status_events(self) -> list[tuple[str, RealTimeEvent]]:
        """Return and forget the status events staged by the writes so far."""

        staged = self._staged_status_events
        self._staged_status_events = []
        return staged

    def staged_server_ids(self) -> set[str]:
        """The servers whose status events are staged, without taking them."""

        return {server_id for server_id, _ in self._staged_status_events}

    def staged_status_event_count(self) -> int:
        """How many status events are staged; also a mark to roll back to."""

        return len(self._staged_status_events)

    def discard_status_events_staged_since(self, mark: int) -> None:
        """Forget the status events staged after ``mark`` (a savepoint rollback).

        ``mark`` is the :meth:`staged_status_event_count` taken when the
        savepoint opened: its writes were undone, so only their events go.
        """

        del self._staged_status_events[mark:]

    async def clear_assignment_after_final_snapshot(
        self, server_id: ServerId, worker_id: WorkerId, *, retry: bool = False
    ) -> bool:
        # Guarded so the late unassign only clears OUR held assignment (issue #847):
        # match only a still desired=stopped row still assigned to worker_id. A start
        # cannot have re-placed during the snapshot window (its unassigned-only CAS
        # saw the held assignment), so the guard normally matches; it makes the clear
        # a no-op rather than a clobber if the row moved by any other path. A retry
        # also matches the row already released, perhaps by the attempt it retries,
        # whose commit landed unanswered (issue #4062), so the release is announced.
        held = ServerModel.assigned_worker_id == worker_id.value
        if retry:
            held = or_(held, ServerModel.assigned_worker_id.is_(None))
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.desired_state == DesiredState.STOPPED.value,
                held,
            )
            .values(
                assigned_worker_id=None,
                awaiting_hydrate=False,
                final_snapshot_refusal=None,
            )
        )
        result = await self._session.execute(stmt)
        cleared = cast("CursorResult[Any]", result).rowcount == 1
        if cleared:
            self._stage_release(server_id)
        return cleared

    async def clear_stale_assignment(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        *,
        observed_at: dt.datetime | None,
        observe_unknown_at: dt.datetime | None = None,
    ) -> bool:
        # clear_assignment_after_final_snapshot's guard, plus the observed_at the
        # caller read (issue #3766): a Worker report since then matches no row. IS
        # NOT DISTINCT FROM lets an expected NULL match a never-observed row only.
        conditions = [
            ServerModel.id == server_id.value,
            ServerModel.desired_state == DesiredState.STOPPED.value,
            ServerModel.assigned_worker_id == worker_id.value,
            ServerModel.observed_at.is_not_distinct_from(observed_at),
        ]
        released: dict[str, Any] = {
            "assigned_worker_id": None,
            "awaiting_hydrate": False,
            "final_snapshot_refusal": None,
        }
        if observe_unknown_at is not None:
            # The state write stages the one frame, the release with it (#3850).
            written = await self._write_observed_state(
                conditions, ObservedState.UNKNOWN, observe_unknown_at, released
            )
            return written == 1
        stmt = update(ServerModel).where(*conditions).values(**released)
        result = await self._session.execute(stmt)
        cleared = cast("CursorResult[Any]", result).rowcount == 1
        if cleared:
            self._stage_release(server_id)
        return cleared

    async def clear_awaiting_hydrate(
        self, server_id: ServerId, worker_id: WorkerId, *, updated_at: dt.datetime
    ) -> bool:
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.assigned_worker_id == worker_id.value,
                ServerModel.updated_at == updated_at,
                ServerModel.awaiting_hydrate.is_(True),
            )
            .values(awaiting_hydrate=False)
        )
        result = await self._session.execute(stmt)
        return cast("CursorResult[Any]", result).rowcount == 1

    async def record_delivered_jar(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        key: str,
        *,
        updated_at: dt.datetime,
    ) -> None:
        # ``jsonb || jsonb`` sets the one key and keeps every other config key as
        # the row holds it (issue #3891).
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.assigned_worker_id == worker_id.value,
                ServerModel.updated_at == updated_at,
            )
            .values(
                config=ServerModel.config.op("||")(
                    literal({JAR_DELIVERED_CONFIG_FIELD: key}, JSONB)
                )
            )
        )
        await self._session.execute(stmt)

    async def mark_awaiting_hydrate(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> bool:
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.assigned_worker_id == worker_id.value,
                ServerModel.awaiting_hydrate.is_(False),
            )
            .values(awaiting_hydrate=True)
        )
        result = await self._session.execute(stmt)
        return cast("CursorResult[Any]", result).rowcount == 1

    async def lock_awaiting_hydrate(self, server_id: ServerId) -> bool:
        # FOR UPDATE, the lock the observed-state write takes, so that write
        # needs no stronger one later in the transaction.
        marked = await self._session.scalar(
            select(ServerModel.awaiting_hydrate)
            .where(ServerModel.id == server_id.value)
            .with_for_update()
        )
        return marked is True

    async def set_final_snapshot_refusal(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        refusal: FinalSnapshotRefusal,
        *,
        retry: bool = False,
    ) -> bool:
        # A release's guard (issue #847): only a stop still holding worker_id
        # takes its answer. Only a change is written and announced, except on a
        # retry, whose earlier attempt may have written it unannounced (#4104).
        value = refusal.value
        conditions = [
            ServerModel.id == server_id.value,
            ServerModel.desired_state == DesiredState.STOPPED.value,
            ServerModel.assigned_worker_id == worker_id.value,
        ]
        if not retry:
            conditions.append(
                ServerModel.final_snapshot_refusal.is_distinct_from(value)
            )
        stmt = (
            update(ServerModel).where(*conditions).values(final_snapshot_refusal=value)
        )
        result = await self._session.execute(stmt)
        changed = cast("CursorResult[Any]", result).rowcount == 1
        if changed:
            self._staged_status_events.append(
                (
                    str(server_id.value),
                    RealTimeEvent(
                        stream=EventStream.STATUS,
                        payload={"final_snapshot_refusal": value},
                    ),
                )
            )
        return changed

    async def record_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        # The row as the release left it: still the same stop's, and unassigned.
        return await self._write_final_snapshot_failure(
            [
                ServerModel.id == server_id.value,
                ServerModel.desired_state == DesiredState.STOPPED.value,
                ServerModel.assigned_worker_id.is_(None),
            ],
            server_id,
            failure,
        )

    async def record_held_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        # The stop still held by the Worker the failure names (issue #4007).
        return await self._write_final_snapshot_failure(
            [
                ServerModel.id == server_id.value,
                ServerModel.desired_state == DesiredState.STOPPED.value,
                ServerModel.assigned_worker_id == failure.worker_id.value,
            ],
            server_id,
            failure,
        )

    async def clear_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        # Guarded on the record the caller read, so a newer failure is kept.
        return await self._write_final_snapshot_failure(
            [
                ServerModel.id == server_id.value,
                ServerModel.final_snapshot_failure == failure.reason,
                ServerModel.final_snapshot_failed_worker_id == failure.worker_id.value,
            ],
            server_id,
            None,
        )

    async def announce_final_snapshot_failure(self, server_id: ServerId) -> None:
        row = (
            await self._session.execute(
                select(
                    ServerModel.final_snapshot_failure,
                    ServerModel.final_snapshot_failed_worker_id,
                ).where(ServerModel.id == server_id.value)
            )
        ).one()
        self._staged_status_events.append(
            (
                str(server_id.value),
                RealTimeEvent(
                    stream=EventStream.STATUS,
                    payload=_failure_payload(
                        None
                        if row.final_snapshot_failure is None
                        or row.final_snapshot_failed_worker_id is None
                        else FinalSnapshotFailure(
                            reason=row.final_snapshot_failure,
                            worker_id=WorkerId(row.final_snapshot_failed_worker_id),
                        )
                    ),
                ),
            )
        )

    async def _write_final_snapshot_failure(
        self,
        conditions: list[ColumnElement[bool]],
        server_id: ServerId,
        failure: FinalSnapshotFailure | None,
    ) -> bool:
        stmt = (
            update(ServerModel).where(*conditions).values(**_failure_columns(failure))
        )
        result = await self._session.execute(stmt)
        changed = cast("CursorResult[Any]", result).rowcount == 1
        if changed:
            self._staged_status_events.append(
                (
                    str(server_id.value),
                    RealTimeEvent(
                        stream=EventStream.STATUS, payload=_failure_payload(failure)
                    ),
                )
            )
        return changed

    async def set_working_set_condition(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        condition: WorkingSetCondition | None,
    ) -> bool:
        columns = _working_set_condition_columns(condition)
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.community_id == community_id.value,
                or_(
                    ServerModel.working_set_condition.is_distinct_from(
                        columns["working_set_condition"]
                    ),
                    ServerModel.working_set_missing_regions.is_distinct_from(
                        columns["working_set_missing_regions"]
                    ),
                ),
            )
            .values(**columns)
        )
        result = await self._session.execute(stmt)
        changed = cast("CursorResult[Any]", result).rowcount == 1
        # The frame that tells live subscribers the condition (issue #900),
        # published by whoever commits the session.
        if changed:
            self._staged_status_events.append(
                (
                    str(server_id.value),
                    RealTimeEvent(
                        stream=EventStream.STATUS,
                        payload={
                            "working_set_condition": (
                                None if condition is None else condition.to_json()
                            )
                        },
                    ),
                )
            )
        return changed

    async def mark_working_set_torn(
        self, server_id: ServerId, worker_id: WorkerId
    ) -> bool:
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.working_set_torn_worker_id.is_(None),
                or_(
                    ServerModel.assigned_worker_id.is_(None),
                    ServerModel.assigned_worker_id == worker_id.value,
                ),
            )
            .values(working_set_torn_worker_id=worker_id.value)
        )
        result = await self._session.execute(stmt)
        changed = cast("CursorResult[Any]", result).rowcount == 1
        if changed:
            self._stage_torn(server_id, worker_id)
        return changed

    async def lock_working_set_torn(self, server_id: ServerId) -> WorkerId | None:
        # FOR NO KEY UPDATE, the lock the placement's UPDATE takes next: it
        # makes a mark's UPDATE wait, and adds no wait of its own.
        marked = await self._session.scalar(
            select(ServerModel.working_set_torn_worker_id)
            .where(ServerModel.id == server_id.value)
            .with_for_update(key_share=True)
        )
        return None if marked is None else WorkerId(marked)

    async def clear_working_set_torn(
        self, community_id: CommunityId, server_id: ServerId
    ) -> bool:
        stmt = (
            update(ServerModel)
            .where(
                ServerModel.id == server_id.value,
                ServerModel.community_id == community_id.value,
                ServerModel.working_set_torn_worker_id.is_not(None),
            )
            .values(working_set_torn_worker_id=None)
        )
        result = await self._session.execute(stmt)
        changed = cast("CursorResult[Any]", result).rowcount == 1
        if changed:
            self._stage_torn(server_id, None)
        return changed

    def _stage_torn(self, server_id: ServerId, worker_id: WorkerId | None) -> None:
        """Stage the frame that tells live subscribers the mark (issue #3204),
        published by whoever commits the session."""

        self._staged_status_events.append(
            (
                str(server_id.value),
                RealTimeEvent(
                    stream=EventStream.STATUS,
                    payload={
                        "working_set_torn_worker_id": (
                            None if worker_id is None else str(worker_id.value)
                        )
                    },
                ),
            )
        )

    def _stage_release(self, server_id: ServerId) -> None:
        """Stage the frame of a release that ends a stop (issue #3818).

        The guard matched a row still assigned, or one a retry's earlier attempt
        may have released unannounced (issue #4062), so live subscribers learn
        the server is free to start again. The release changes nothing else but
        the refusal it clears with the assignment (issue #4054).
        """

        self._staged_status_events.append(
            (
                str(server_id.value),
                RealTimeEvent(
                    stream=EventStream.STATUS,
                    payload={
                        "assigned_worker_id": None,
                        "final_snapshot_refusal": None,
                    },
                ),
            )
        )

    async def mark_worker_servers_unknown(
        self, worker_id: WorkerId, observed_at: dt.datetime
    ) -> int:
        # A row observed later than this write's stamp is left alone (issue #4092):
        # the disconnected session's own reports, and the writes that converge its
        # answers, carry the instant the API read them (issues #4117, #4118), all
        # before it, so a later stamp is a report of the Worker's next session,
        # which this write, landing late, must not overwrite. Only a backwards
        # step of the wall clock between the session's last read and this stamp
        # leaves one of the session's own later. An equal stamp is still marked,
        # as a report stamped at the same instant is not newer. The condition sits
        # in the locking read, which re-checks it once a lock is granted, so it holds
        # against a report that commits while this write waits; and it covers both
        # writes below, so the crashed row's stamp never moves back either.
        # A row this write leaves in its state (unknown, or crashed under a stopped
        # intent) is written only to move its stamp, so at this very stamp it is
        # not written again (issue #4144): the reconciler repeats the
        # write on every tick while a row it keeps leaves the Worker selected. At
        # an earlier stamp it still takes this one: a report read before the
        # disconnect that lands after this write is then dropped by the
        # monotonic guard, not applied over the unknown (issue #4118).
        # A crashed row keeps its state (issue #3885), as the startup reset leaves
        # it: the Worker has already forgotten the crashed instance, so the row
        # stays truthful, and its stored crash keeps explaining it.
        # Under a stopped intent the crashed row still takes the new stamp, and
        # only the stamp: its release then waits a full grace from the
        # disconnect, so a Worker back within it can still take the final
        # snapshot. Not through _write_observed_state, which would clear the
        # stored crash; and not under a running intent, where a newer stamp
        # would hold back a restart a later write re-armed
        # (Server.crash_not_restarted). The state is unchanged, so no frame.
        # Every row either write touches is locked first, in one statement in id
        # order. Two id-ordered sweeps could still deadlock with another
        # id-ordered locker (mark_sync_pending's FOR KEY SHARE), as the second
        # would ask for a lower id after a higher one.
        crashed = ObservedState.CRASHED.value
        kept_states = [ObservedState.UNKNOWN.value, crashed]
        locked = (
            await self._session.execute(
                select(ServerModel.id, ServerModel.observed_state)
                .where(
                    ServerModel.assigned_worker_id == worker_id.value,
                    or_(
                        ServerModel.observed_state != crashed,
                        ServerModel.desired_state == DesiredState.STOPPED.value,
                    ),
                    or_(
                        ServerModel.observed_at.is_(None),
                        ServerModel.observed_at < observed_at,
                        and_(
                            ServerModel.observed_at == observed_at,
                            ServerModel.observed_state.notin_(kept_states),
                        ),
                    ),
                )
                .order_by(ServerModel.id)
                .with_for_update()
            )
        ).all()
        invalidated = [row.id for row in locked if row.observed_state != crashed]
        stamped = [row.id for row in locked if row.observed_state == crashed]
        if invalidated:
            # Its own locking read re-reads only rows held above.
            await self._write_observed_state(
                [ServerModel.id.in_(invalidated)], ObservedState.UNKNOWN, observed_at
            )
        if stamped:
            await self._session.execute(
                update(ServerModel)
                .where(ServerModel.id.in_(stamped))
                .values(observed_at=observed_at)
            )
        return sum(row.observed_state not in kept_states for row in locked)

    async def workers_with_trusted_observed_state(self) -> set[WorkerId]:
        stmt = (
            select(ServerModel.assigned_worker_id)
            .where(
                ServerModel.assigned_worker_id.is_not(None),
                ServerModel.observed_state.notin_(
                    [ObservedState.UNKNOWN.value, ObservedState.CRASHED.value]
                ),
            )
            .distinct()
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return {WorkerId(row) for row in rows if row is not None}

    async def reset_unverifiable_observed_states(self, observed_at: dt.datetime) -> int:
        # Assigned rows whose observed state is non-terminal (an in-flight cache
        # of a worker report). Terminal/cache-stable states (stopped, crashed,
        # unknown) stay truthful across a restart, so they are excluded.
        # No monotonic guard (issue #216): this is a bulk cache-invalidation marking
        # state LESS certain (-> unknown) on API restart, and must always win
        # regardless of the row's observed_at.
        return await self._write_observed_state(
            [
                ServerModel.assigned_worker_id.is_not(None),
                ServerModel.observed_state.in_(
                    [
                        ObservedState.STARTING.value,
                        ObservedState.RUNNING.value,
                        ObservedState.STOPPING.value,
                        ObservedState.RESTARTING.value,
                    ]
                ),
            ],
            ObservedState.UNKNOWN,
            observed_at,
        )

    async def running_assignment_ids_for_worker(
        self, worker_id: WorkerId, *, max_memory_limit_mb: int | None
    ) -> dict[str, int]:
        # Also read each server's config blob so the rebuild restores committed
        # memory, not just the count (#843); the limit is derived as the placement
        # path derives it: capped at the operator's max (issue #5042), that max for
        # a server with none of its own (issue #4772), 0 when neither is set.
        stmt = select(ServerModel.id, ServerModel.config).where(
            ServerModel.assigned_worker_id == worker_id.value,
            ServerModel.desired_state == DesiredState.RUNNING.value,
        )
        rows = (await self._session.execute(stmt)).all()
        return {
            str(row.id): effective_memory_limit_mb(
                dict(row.config), max_memory_limit_mb
            )
            or 0
            for row in rows
        }

    async def list_desired_running_assigned(self) -> list[Server]:
        stmt = select(ServerModel).where(
            ServerModel.desired_state == DesiredState.RUNNING.value,
            ServerModel.assigned_worker_id.is_not(None),
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_server(row) for row in rows]

    async def list_observed_running_bedrock(self) -> list[Server]:
        stmt = select(ServerModel).where(
            ServerModel.observed_state == ObservedState.RUNNING.value,
            ServerModel.bedrock_port.is_not(None),
            ServerModel.assigned_worker_id.is_not(None),
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_server(row) for row in rows]

    async def list_all(self) -> list[Server]:
        stmt = select(ServerModel)
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_server(row) for row in rows]

    async def list_reconcilable(self) -> list[Server]:
        running = DesiredState.RUNNING.value
        stopped = DesiredState.STOPPED.value
        stmt = select(ServerModel).where(
            or_(
                # desired=running but observed neither starting nor running
                # (start never delivered, or a Worker-reported crash).
                and_(
                    ServerModel.desired_state == running,
                    ServerModel.observed_state.notin_(
                        [ObservedState.STARTING.value, ObservedState.RUNNING.value]
                    ),
                ),
                # desired=running with no assigned Worker (compensation-failure
                # orphan); caught regardless of observed state.
                and_(
                    ServerModel.desired_state == running,
                    ServerModel.assigned_worker_id.is_(None),
                ),
                # desired=stopped but the Worker still reports it running.
                and_(
                    ServerModel.desired_state == stopped,
                    ServerModel.observed_state == ObservedState.RUNNING.value,
                ),
                # desired=stopped, observed=stopped, still assigned (issue #847,
                # bug 2): a stop wedged because its deferred unassign never ran (an
                # API crash or HTTP-task cancellation mid final-snapshot). No other
                # path converges this triple — StartServer's unassigned-only CAS
                # 409s before flipping desired, and the sink no longer unassigns —
                # so the reconciler's stale-stop arm releases the assignment.
                and_(
                    ServerModel.desired_state == stopped,
                    ServerModel.observed_state == ObservedState.STOPPED.value,
                    ServerModel.assigned_worker_id.is_not(None),
                ),
                # desired=stopped, observed=unknown, still assigned (issue #1599):
                # a stop interrupted mid-flight (API restart maps STOPPING->unknown,
                # or worker disconnect sets unknown without unassigning) wedges the
                # row — no other path recovers it. The reconciler routes this to
                # redispatch_stop (connected worker) or clear_stale_assignment
                # (disconnected worker).
                and_(
                    ServerModel.desired_state == stopped,
                    ServerModel.observed_state == ObservedState.UNKNOWN.value,
                    ServerModel.assigned_worker_id.is_not(None),
                ),
                # desired=stopped, observed=crashed, still assigned (issue #2439):
                # the process died on its own under a stop intent (typically a stop
                # whose dispatch failed, leaving (stopped, running, assigned), with
                # the process then exiting before the reconciler's grace lapsed).
                # This one WEDGES without this arm: crashed is terminal, so the
                # worker sends no further StatusChange and
                # reset_unverifiable_observed_states (API restart) deliberately
                # leaves it alone as still-truthful. Nothing else flags the row
                # either — is_at_rest() reads true — so the assignment stands and
                # every later start 409s on the unassigned-only CAS. A disconnect
                # does not rescue it either: it keeps a crashed row crashed (issue
                # #3885).
                and_(
                    ServerModel.desired_state == stopped,
                    ServerModel.observed_state == ObservedState.CRASHED.value,
                    ServerModel.assigned_worker_id.is_not(None),
                ),
                # desired=stopped, observed=stopping, still assigned (issue #2452):
                # a stop whose dispatch failed AFTER the worker emitted stopping on
                # entry to its Stop. Both of the worker's Stop failure paths (the
                # kill call erroring, and the container surviving the kill) restore
                # the pre-stop state WITHOUT emitting, so no terminal report ever
                # follows and observed sticks at stopping. This WEDGES the row
                # completely: is_at_rest() is false so file/backup/restore/delete all
                # 409 "unsettled", StopServer and RestartServer raise
                # InvalidLifecycleTransitionError (desired is already stopped) and
                # StartServer 409s on the unassigned-only CAS. The reconciler routes
                # this to redispatch_stop (connected worker) or
                # clear_stale_assignment (disconnected worker).
                and_(
                    ServerModel.desired_state == stopped,
                    ServerModel.observed_state == ObservedState.STOPPING.value,
                    ServerModel.assigned_worker_id.is_not(None),
                ),
            )
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_server(row) for row in rows]

    async def existing_ids(self, server_ids: list[ServerId]) -> set[ServerId]:
        if not server_ids:
            return set()
        # One uuid[] parameter, not one per id: asyncpg caps a statement at 32767
        # bind parameters, and a registration can list more ids than that (#3807).
        ids = bindparam(
            "server_ids",
            [sid.value for sid in server_ids],
            type_=ARRAY(ServerModel.id.expression.type),
        )
        stmt = select(ServerModel.id).where(ServerModel.id == any_(ids))
        rows = (await self._session.execute(stmt)).scalars().all()
        return {ServerId(row) for row in rows}

    async def delete(self, server_id: ServerId) -> None:
        stmt = (
            delete(ServerModel)
            .where(ServerModel.id == server_id.value)
            .returning(ServerModel.community_id)
        )
        community_id = (await self._session.execute(stmt)).scalar_one_or_none()
        if community_id is not None:
            # The community stream's frame for the deleted server, published by
            # whoever commits the session (issue #3308). It carries the
            # community the row named: once the row is gone, no lookup can.
            self._staged_status_events.append(
                (
                    str(server_id.value),
                    server_set_event(
                        change=ServerSetChange.DELETED,
                        community_id=str(community_id),
                    ),
                )
            )
