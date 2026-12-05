"""Async-SQLAlchemy implementations of the schedule repository Ports (#1835).

Work on an ``AsyncSession`` owned by the enclosing ``UnitOfWork``; they stage
rows and run reads but never commit — commit is the unit of work's job
(DATABASE.md Section 1). Rows are translated to/from the framework-free domain
entities here, including the ``payload`` jsonb: the ``Schedule`` entity carries
the per-action payload as typed fields (``command`` / ``warning_steps`` /
``only_when_running``), which serialize to ``{"command": ...}`` /
``{"warnings": [...]}`` / ``{"only_when_running": <bool>}`` / ``{}``.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mc_server_dashboard_api.servers.adapters.integrity import (
    translate_integrity_error,
)
from mc_server_dashboard_api.servers.adapters.schedule_models import (
    ScheduleModel,
    ScheduleRunModel,
)
from mc_server_dashboard_api.servers.domain.schedule import (
    Cadence,
    Schedule,
    ScheduleAction,
    ScheduleId,
    ScheduleRun,
    ScheduleRunId,
    ScheduleRunOutcome,
    WarningStep,
)
from mc_server_dashboard_api.servers.domain.schedule_repository import (
    ScheduleRef,
    ScheduleRepository,
    ScheduleRunRepository,
)
from mc_server_dashboard_api.servers.domain.value_objects import ServerId

_LOG = logging.getLogger(__name__)


def _payload_json(schedule: Schedule) -> dict[str, Any]:
    if schedule.command is not None:
        return {"command": schedule.command}
    if schedule.only_when_running is not None:
        return {"only_when_running": schedule.only_when_running}
    if schedule.warning_steps:
        return {
            "warnings": [
                {"offset_minutes": step.offset_minutes, "message": step.message}
                for step in schedule.warning_steps
            ]
        }
    return {}


def _warning_steps(payload: dict[str, Any]) -> tuple[WarningStep, ...]:
    return tuple(
        WarningStep(offset_minutes=step["offset_minutes"], message=step["message"])
        for step in payload.get("warnings", ())
    )


def _to_schedule(row: ScheduleModel) -> Schedule:
    return Schedule(
        id=ScheduleId(row.id),
        server_id=ServerId(row.server_id),
        name=row.name,
        action=ScheduleAction(row.action),
        cadence=Cadence(cron=row.cron, interval_seconds=row.interval_seconds),
        enabled=row.enabled,
        created_at=row.created_at,
        updated_at=row.updated_at,
        timezone=row.timezone,
        command=row.payload.get("command"),
        warning_steps=_warning_steps(row.payload),
        only_when_running=row.payload.get("only_when_running"),
        next_run_at=row.next_run_at,
        last_run_at=row.last_run_at,
        created_by=row.created_by,
    )


def _safe_hydrate(
    rows: Iterable[ScheduleModel],
) -> tuple[list[Schedule], list[uuid.UUID]]:
    """Hydrate schedule rows, skipping any that fail domain validation.

    Defense-in-depth (issue #1856): a row whose data violates a domain
    invariant (e.g. ``interval_seconds`` below the floor from a past migration
    bug or a manual DB edit) is logged and skipped rather than failing the
    entire list — one bad row must not stop the fleet's schedules.

    Returns the hydrated schedules and the ids of the rows that failed. The
    runner's polls quarantine them (issue #2150) — an enabled corrupt row would
    otherwise stay perpetually due, respooling this warning every tick; the
    admin/UI read paths (issue #2712) only need the skip, and discard the ids.
    """

    result: list[Schedule] = []
    failed_ids: list[uuid.UUID] = []
    for row in rows:
        try:
            result.append(_to_schedule(row))
        except Exception:  # noqa: BLE001 - skip-and-log, never propagate
            _LOG.warning(
                "schedule row %s failed to hydrate; skipping",
                row.id,
                exc_info=True,
            )
            failed_ids.append(row.id)
    return result, failed_ids


class SqlAlchemyScheduleRepository(ScheduleRepository):
    """:class:`ScheduleRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, schedule: Schedule) -> None:
        self._session.add(
            ScheduleModel(
                id=schedule.id.value,
                server_id=schedule.server_id.value,
                name=schedule.name,
                action=schedule.action.value,
                payload=_payload_json(schedule),
                cron=schedule.cadence.cron,
                interval_seconds=schedule.cadence.interval_seconds,
                timezone=schedule.timezone,
                enabled=schedule.enabled,
                next_run_at=schedule.next_run_at,
                last_run_at=schedule.last_run_at,
                created_by=schedule.created_by,
                created_at=schedule.created_at,
                updated_at=schedule.updated_at,
            )
        )

    async def get_by_id(self, schedule_id: ScheduleId) -> Schedule | None:
        # A row that fails domain validation reads as absent (issue #2712): the
        # operator the quarantine log sent here gets a 404, not a 500. Deleting
        # it does not go through here — see get_ref.
        row = await self._session.get(ScheduleModel, schedule_id.value)
        if row is None:
            return None
        hydrated, _ = _safe_hydrate([row])
        return hydrated[0] if hydrated else None

    async def lock(self, schedule_id: ScheduleId) -> Schedule | None:
        stmt = (
            select(ScheduleModel)
            .where(ScheduleModel.id == schedule_id.value)
            .with_for_update()
        )
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        if row is None:
            return None
        hydrated, _ = _safe_hydrate([row])
        return hydrated[0] if hydrated else None

    async def get_ref(self, schedule_id: ScheduleId) -> ScheduleRef | None:
        # Identity, owning server and action straight off the row, with no
        # domain hydration, so the delete path resolves a corrupt row too
        # (issue #2712). ``action`` is pinned to the enum by the table's
        # ``ck_schedule_action`` CHECK.
        row = await self._session.get(ScheduleModel, schedule_id.value)
        if row is None:
            return None
        return ScheduleRef(
            id=ScheduleId(row.id),
            server_id=ServerId(row.server_id),
            action=ScheduleAction(row.action),
        )

    async def list_due(self, now: dt.datetime) -> list[Schedule]:
        # The runner's due poll over the partial index ``ix_schedule_next_run_at``
        # (enabled rows only); a NULL next_run_at (a disabled schedule) fails the
        # ``<= now`` predicate and is excluded.
        stmt = (
            select(ScheduleModel)
            .where(ScheduleModel.enabled, ScheduleModel.next_run_at <= now)
            .order_by(ScheduleModel.next_run_at, ScheduleModel.id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        schedules, failed_ids = _safe_hydrate(rows)
        if failed_ids:
            await self._quarantine(failed_ids)
        return schedules

    async def list_warning_candidates(
        self, now: dt.datetime, until: dt.datetime
    ) -> list[Schedule]:
        # The warning look-ahead over the same partial index as list_due: enabled
        # stop/restart rows whose occurrence is still ahead but within the maximum
        # warning offset (now < next_run_at <= until). Only stop/restart carry
        # warnings (the entity invariant), so other actions are excluded here.
        stmt = (
            select(ScheduleModel)
            .where(
                ScheduleModel.enabled,
                ScheduleModel.action.in_(
                    (ScheduleAction.STOP.value, ScheduleAction.RESTART.value)
                ),
                ScheduleModel.next_run_at > now,
                ScheduleModel.next_run_at <= until,
            )
            .order_by(ScheduleModel.next_run_at, ScheduleModel.id)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        schedules, failed_ids = _safe_hydrate(rows)
        if failed_ids:
            await self._quarantine(failed_ids)
        return schedules

    async def _quarantine(self, ids: list[uuid.UUID]) -> None:
        # Disable rows that failed hydration (issue #2150): a corrupt row the
        # domain can't load would otherwise stay perpetually due, respooling the
        # hydration warning every tick and silently never firing. Disabling drops
        # it from both list_due and list_warning_candidates (each filters WHERE
        # enabled), so the quarantine is self-limiting — at most one disable and
        # one log per row. next_run_at is cleared to keep the disabled-row
        # invariant (a disabled schedule carries no next_run_at). The ``enabled``
        # guard mirrors advance_run_state's idempotency; this staged UPDATE is
        # committed by the enclosing unit of work (the runner commits its poll).
        stmt = (
            update(ScheduleModel)
            .where(ScheduleModel.id.in_(ids), ScheduleModel.enabled)
            .values(enabled=False, next_run_at=None)
        )
        await self._session.execute(stmt)
        for row_id in ids:
            _LOG.error(
                "schedule row %s quarantined (disabled) after hydration failure; "
                "correct or delete the row to re-enable it",
                row_id,
            )

    async def list_for_server(self, server_id: ServerId) -> list[Schedule]:
        stmt = (
            select(ScheduleModel)
            .where(ScheduleModel.server_id == server_id.value)
            .order_by(ScheduleModel.name)
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        # The admin/UI listing: a corrupt row is logged and omitted rather than
        # failing the whole page (issue #2712). No quarantine — this read path
        # never commits, so a staged disable would only roll back; the runner's
        # polls own that write.
        schedules, _ = _safe_hydrate(rows)
        return schedules

    async def enabled_backup_server_ids(
        self, server_ids: Iterable[ServerId]
    ) -> set[ServerId]:
        ids = [server_id.value for server_id in server_ids]
        if not ids:
            return set()
        stmt = (
            select(ScheduleModel.server_id)
            .where(
                ScheduleModel.server_id.in_(ids),
                ScheduleModel.action == ScheduleAction.BACKUP.value,
                ScheduleModel.enabled,
            )
            .distinct()
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return {ServerId(row) for row in rows}

    async def update(self, schedule: Schedule) -> None:
        # A staged UPDATE of the mutable fields; commit is the unit of work's
        # job. A missing id matches no row — a harmless no-op.
        stmt = (
            update(ScheduleModel)
            .where(ScheduleModel.id == schedule.id.value)
            .values(
                name=schedule.name,
                action=schedule.action.value,
                payload=_payload_json(schedule),
                cron=schedule.cadence.cron,
                interval_seconds=schedule.cadence.interval_seconds,
                timezone=schedule.timezone,
                enabled=schedule.enabled,
                next_run_at=schedule.next_run_at,
                last_run_at=schedule.last_run_at,
                updated_at=schedule.updated_at,
            )
        )
        try:
            await self._session.execute(stmt)
        except IntegrityError as exc:
            # A rename UPDATE violates ``uq_schedule_server_id_name`` at execute
            # time, inside the transaction (unlike a staged INSERT, which flushes
            # at commit), so the constraint -> domain-error translation must run
            # here for a concurrent racer to surface typed (409) rather than as a
            # raw 500. The enclosing UnitOfWork rolls the transaction back.
            translate_integrity_error(exc)
            raise

    async def advance_run_state(
        self,
        schedule_id: ScheduleId,
        *,
        fired_occurrence: dt.datetime,
        next_run_at: dt.datetime,
        last_run_at: dt.datetime | None,
    ) -> None:
        # Only the runner's bookkeeping columns, guarded ``WHERE enabled AND
        # next_run_at = fired_occurrence`` so a concurrently disabled/deleted
        # schedule matches no row (the Port's silent-skip contract) and a
        # concurrent CRUD edit that changed the cadence (and recomputed
        # next_run_at) is never clobbered — the concurrent edit's value wins.
        stmt = (
            update(ScheduleModel)
            .where(
                ScheduleModel.id == schedule_id.value,
                ScheduleModel.enabled,
                ScheduleModel.next_run_at == fired_occurrence,
            )
            .values(next_run_at=next_run_at, last_run_at=last_run_at)
        )
        await self._session.execute(stmt)

    async def delete(self, schedule_id: ScheduleId) -> None:
        stmt = delete(ScheduleModel).where(ScheduleModel.id == schedule_id.value)
        await self._session.execute(stmt)


def _to_run(row: ScheduleRunModel) -> ScheduleRun:
    return ScheduleRun(
        id=ScheduleRunId(row.id),
        schedule_id=ScheduleId(row.schedule_id),
        started_at=row.started_at,
        finished_at=row.finished_at,
        outcome=ScheduleRunOutcome(row.outcome),
        detail=row.detail,
    )


class SqlAlchemyScheduleRunRepository(ScheduleRunRepository):
    """:class:`ScheduleRunRepository` adapter over an ``AsyncSession``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, run: ScheduleRun) -> None:
        # Executed rather than staged, so a run already recorded under this id
        # is left as it is instead of failing the COMMIT on the primary key
        # (issue #4141).
        stmt = (
            pg_insert(ScheduleRunModel)
            .values(
                id=run.id.value,
                schedule_id=run.schedule_id.value,
                started_at=run.started_at,
                finished_at=run.finished_at,
                outcome=run.outcome.value,
                detail=run.detail,
            )
            .on_conflict_do_nothing(index_elements=[ScheduleRunModel.id])
        )
        await self._session.execute(stmt)

    async def list_for_schedule(self, schedule_id: ScheduleId) -> list[ScheduleRun]:
        stmt = (
            select(ScheduleRunModel)
            .where(ScheduleRunModel.schedule_id == schedule_id.value)
            .order_by(ScheduleRunModel.started_at.desc(), ScheduleRunModel.id.desc())
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_run(row) for row in rows]

    async def prune_for_schedule(self, schedule_id: ScheduleId, *, keep: int) -> None:
        # Select the ids past the newest ``keep`` (same newest-first order as the
        # history listing) and delete them. A two-step delete keeps the statement
        # portable rather than relying on a DELETE ... USING a LIMIT subquery.
        stale = (
            select(ScheduleRunModel.id)
            .where(ScheduleRunModel.schedule_id == schedule_id.value)
            .order_by(ScheduleRunModel.started_at.desc(), ScheduleRunModel.id.desc())
            .offset(keep)
        )
        ids = (await self._session.execute(stale)).scalars().all()
        if ids:
            await self._session.execute(
                delete(ScheduleRunModel).where(ScheduleRunModel.id.in_(ids))
            )
