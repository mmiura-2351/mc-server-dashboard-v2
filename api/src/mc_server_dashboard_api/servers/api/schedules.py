"""HTTP edge for the general scheduler's CRUD surface (epic #649, issue #1837).

Routes live under ``/communities/{community_id}/servers/{server_id}/schedules``
(+ ``/{schedule_id}`` and ``/{schedule_id}/runs``). A schedule is a per-server
resource, so the gate is per-server (``resource_type='server'``): a resource grant
on one server opens exactly that server's schedules (FR-AUTHZ-2).

Reads require ``schedule:read``. Writes are **two-layer**: ``schedule:manage`` and
the permission for the action the schedule performs (``command`` ->
``server:command``, ``start`` -> ``server:start``, ``stop`` -> ``server:stop``,
``restart`` -> ``server:restart``, ``backup`` -> ``backup:schedule``). So
``schedule:manage`` alone cannot schedule an action the caller could not run
directly. Layer-1 membership is enforced at the edge (non-member -> 404, no
existence signal); the write routes defer the two-layer Layer-2 decision to the
use case (which knows the action) via a resource-scoped ``authorize`` callable,
and a denied permission is a 403 carrying the missing code in the ``permission``
member.

**Authorization is write-time only (deliberate).** The gate is checked when a
schedule is created or edited; the runner (#1838) later executes each occurrence
as the *system*. Revoking a member's permission does not stop schedules they
already created — a caller holding ``schedule:manage`` plus the schedule's action
permission must disable or delete them (disable and delete are writes, so the
same two-layer gate applies).

The router is thin: it resolves use cases via dependency injection, runs them,
serialises the result, translates domain errors to HTTP codes, and audits the
mutations (FR-AUD-1).
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.community.domain.value_objects import AuthUser, Permission
from mc_server_dashboard_api.dependencies import (
    DeferredAuthz,
    get_audit_recorder,
    get_create_schedule,
    get_delete_schedule,
    get_list_schedule_runs,
    get_list_schedules,
    get_preview_schedule,
    get_read_schedule,
    get_update_schedule,
    require_deferred_authz,
    require_permission,
)
from mc_server_dashboard_api.http_body_limit import RequestBodyLimitRoute
from mc_server_dashboard_api.http_datetime import UtcDatetime
from mc_server_dashboard_api.http_problem import ProblemException, problem
from mc_server_dashboard_api.servers.api.console_line import (
    ConsoleLine,
    WarningMessage,
)
from mc_server_dashboard_api.servers.application.schedules import (
    CreateSchedule,
    DeleteSchedule,
    ListScheduleRuns,
    ListSchedules,
    PreviewSchedule,
    ReadSchedule,
    UpdateSchedule,
    WarningStepInput,
)
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidCronExpressionError,
    InvalidScheduleCadenceError,
    InvalidScheduleError,
    InvalidScheduleNameError,
    InvalidSchedulePayloadError,
    InvalidScheduleTimezoneError,
    PermissionDeniedError,
    ScheduleNameAlreadyExistsError,
    ScheduleNotFoundError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.schedule import (
    DEFAULT_TIMEZONE,
    MAX_CRON_LENGTH,
    MAX_INTERVAL_SECONDS,
    Schedule,
    ScheduleAction,
    ScheduleId,
    ScheduleRun,
    ScheduleRunOutcome,
)
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId

router = APIRouter(route_class=RequestBodyLimitRoute)

_SERVER_RESOURCE_TYPE = "server"


class WarningStepBody(BaseModel):
    """A pre-action player-warning step for a stop/restart schedule (#1839)."""

    offset_minutes: int
    message: WarningMessage = Field(min_length=1)


class CreateScheduleRequest(BaseModel):
    name: str = Field(min_length=1)
    action: ScheduleAction
    cron: str | None = Field(default=None, max_length=MAX_CRON_LENGTH)
    interval_seconds: int | None = Field(default=None, le=MAX_INTERVAL_SECONDS)
    timezone: str = DEFAULT_TIMEZONE
    enabled: bool = True
    command: ConsoleLine | None = None
    warning_steps: list[WarningStepBody] | None = None
    only_when_running: bool | None = Field(
        default=None,
        description=(
            "Backup only: skip an occurrence that finds the server stopped. "
            "Omitted on a backup schedule it defaults to true; set on any "
            "other action it is rejected (422 invalid_payload)."
        ),
    )


class UpdateScheduleRequest(BaseModel):
    """A partial edit. An omitted field keeps its value; ``warning_steps: []``
    clears the steps (distinct from omitting it). The action is immutable."""

    name: str | None = Field(default=None, min_length=1)
    cron: str | None = Field(default=None, max_length=MAX_CRON_LENGTH)
    interval_seconds: int | None = Field(default=None, le=MAX_INTERVAL_SECONDS)
    timezone: str | None = None
    enabled: bool | None = None
    command: ConsoleLine | None = None
    warning_steps: list[WarningStepBody] | None = None
    only_when_running: bool | None = Field(
        default=None,
        description=(
            "Backup only: skip an occurrence that finds the server stopped. "
            "Omitted, it keeps its value; set on any other action it is "
            "rejected (422 invalid_payload)."
        ),
    )


class WarningStepResponse(BaseModel):
    offset_minutes: int
    message: str


class ScheduleResponse(BaseModel):
    """Public view of a schedule (issue #1837)."""

    id: str
    server_id: str
    name: str
    action: str
    cron: str | None
    interval_seconds: int | None
    timezone: str
    enabled: bool
    command: str | None
    warning_steps: list[WarningStepResponse]
    only_when_running: bool | None = Field(
        description=(
            "Backup only: whether an occurrence that finds the server stopped "
            "is skipped. Always a boolean on a backup schedule, null on every "
            "other action."
        ),
    )
    next_run_at: UtcDatetime | None
    last_run_at: UtcDatetime | None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    created_by: str | None

    @classmethod
    def from_entity(cls, schedule: Schedule) -> "ScheduleResponse":
        return cls(
            id=str(schedule.id.value),
            server_id=str(schedule.server_id.value),
            name=schedule.name,
            action=schedule.action.value,
            cron=schedule.cadence.cron,
            interval_seconds=schedule.cadence.interval_seconds,
            timezone=schedule.timezone,
            enabled=schedule.enabled,
            command=schedule.command,
            warning_steps=[
                WarningStepResponse(
                    offset_minutes=step.offset_minutes, message=step.message
                )
                for step in schedule.warning_steps
            ],
            only_when_running=schedule.only_when_running,
            next_run_at=schedule.next_run_at,
            last_run_at=schedule.last_run_at,
            created_at=schedule.created_at,
            updated_at=schedule.updated_at,
            created_by=(
                None if schedule.created_by is None else str(schedule.created_by)
            ),
        )


class ScheduleRunResponse(BaseModel):
    """Public view of one recorded schedule execution (issue #1837)."""

    id: str
    schedule_id: str
    started_at: UtcDatetime
    finished_at: UtcDatetime
    outcome: ScheduleRunOutcome
    detail: str | None

    @classmethod
    def from_entity(cls, run: ScheduleRun) -> "ScheduleRunResponse":
        return cls(
            id=str(run.id.value),
            schedule_id=str(run.schedule_id.value),
            started_at=run.started_at,
            finished_at=run.finished_at,
            outcome=run.outcome,
            detail=run.detail,
        )


def _warning_inputs(
    steps: list[WarningStepBody] | None,
) -> list[WarningStepInput] | None:
    if steps is None:
        return None
    return [(step.offset_minutes, step.message) for step in steps]


@router.post(
    "/communities/{community_id}/servers/{server_id}/schedules",
    status_code=status.HTTP_201_CREATED,
)
async def create_schedule(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: CreateScheduleRequest,
    authz: Annotated[
        DeferredAuthz,
        Depends(
            require_deferred_authz(
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[CreateSchedule, Depends(get_create_schedule)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> ScheduleResponse:
    """Create a per-server schedule.

    Requires `schedule:manage` **and** the action's own permission
    (`command`→`server:command`, `start`→`server:start`, `stop`→`server:stop`,
    `restart`→`server:restart`, `backup`→`backup:schedule`), so `schedule:manage`
    alone cannot schedule an action the caller could not run directly. The
    cadence is `cron` XOR `interval_seconds`; `timezone` is an IANA zone.
    `command` is required for the `command` action; `warning_steps` (at most 5,
    positive distinct offsets ≤ 120 minutes) only on `stop`/`restart` — they are
    broadcast as a fixed `say` message, so they need no `server:command`.
    `only_when_running` only on `backup` (defaults to `true` when omitted): an
    occurrence that finds the server stopped is recorded as `skipped`.

    Authorization is **write-time only**: the runner later executes each
    occurrence as the system, so revoking a permission does not stop existing
    schedules — they must be disabled or deleted (the same write gate).

    `next_run_at` is computed from the cadence when `enabled`; `null` while
    disabled. A missing permission is 403 with the code in the `permission`
    member; a duplicate name is 409; validation failures are 422 with a typed
    reason (`invalid_cron`, `invalid_cadence`, `invalid_timezone`,
    `invalid_payload`, `invalid_schedule_name`).
    """

    authorized = authz.auth_user
    try:
        schedule = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            authorize=authz.authorize,
            name=body.name,
            action=body.action,
            cron=body.cron,
            interval_seconds=body.interval_seconds,
            timezone=body.timezone,
            enabled=body.enabled,
            command=body.command,
            warning_steps=_warning_inputs(body.warning_steps),
            only_when_running=body.only_when_running,
            created_by=authorized.user_id.value,
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    except PermissionDeniedError as exc:
        raise _forbidden(exc.permission) from exc
    except ScheduleNameAlreadyExistsError as exc:
        raise _conflict("schedule_name_exists") from exc
    except InvalidScheduleError as exc:
        raise _schedule_unprocessable(exc) from exc
    await _record(
        recorder, ops.SCHEDULE_CREATE, authorized, community_id, schedule.id.value
    )
    return ScheduleResponse.from_entity(schedule)


@router.get("/communities/{community_id}/servers/{server_id}/schedules")
async def list_schedules(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("schedule:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ListSchedules, Depends(get_list_schedules)],
) -> list[ScheduleResponse]:
    """List a server's schedules, ordered by name.

    Requires `schedule:read` (per-server: a resource grant on this server
    suffices). A server outside the community 404s with no existence signal.
    """

    try:
        schedules = await use_case(
            community_id=CommunityId(community_id), server_id=ServerId(server_id)
        )
    except ServerNotFoundError as exc:
        raise _not_found() from exc
    return [ScheduleResponse.from_entity(schedule) for schedule in schedules]


class PreviewScheduleRequest(BaseModel):
    """Cadence + timezone for a dry-run next-runs computation (issue #1867).

    ``schedule_id`` names the schedule being edited, so an interval preview is
    that schedule's exact grid, jitter included (issue #4796).
    """

    cron: str | None = Field(default=None, max_length=MAX_CRON_LENGTH)
    interval_seconds: int | None = Field(default=None, le=MAX_INTERVAL_SECONDS)
    timezone: str = DEFAULT_TIMEZONE
    schedule_id: uuid.UUID | None = None


class PreviewScheduleResponse(BaseModel):
    next_runs: list[UtcDatetime]


# NOTE: the preview route is registered BEFORE the ``/{schedule_id}`` routes
# so the literal ``preview`` segment is never captured by the UUID path
# parameter (FastAPI matches in registration order).
@router.post("/communities/{community_id}/servers/{server_id}/schedules/preview")
async def preview_schedule(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    body: PreviewScheduleRequest,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("schedule:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[PreviewSchedule, Depends(get_preview_schedule)],
) -> PreviewScheduleResponse:
    """Preview the next 5 occurrences of a cadence without creating a schedule.

    Validates the cron expression and timezone using the same domain rules as
    create — a 422 with the same typed reasons (``invalid_cron``,
    ``invalid_cadence``, ``invalid_timezone``).  Requires ``schedule:read``.

    An interval cadence lists the epoch-anchored grid the schedule fires on.
    With ``schedule_id`` it is that schedule's exact next runs; without it the
    grid is unshifted, and the saved schedule fires a fixed offset below 10% of
    the interval after each instant. The id is not looked up.
    """

    try:
        runs = use_case(
            cron=body.cron,
            interval_seconds=body.interval_seconds,
            timezone=body.timezone,
            schedule_id=(
                None if body.schedule_id is None else ScheduleId(body.schedule_id)
            ),
        )
    except InvalidScheduleError as exc:
        raise _schedule_unprocessable(exc) from exc
    return PreviewScheduleResponse(next_runs=runs)


@router.get("/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}")
async def read_schedule(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    schedule_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("schedule:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ReadSchedule, Depends(get_read_schedule)],
) -> ScheduleResponse:
    """Read one schedule.

    Requires `schedule:read`. A schedule on another server (or a server outside
    the community) 404s the same as a wholly unknown id — no existence signal.
    `next_run_at` is `null` exactly while the schedule is disabled.
    """

    try:
        schedule = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            schedule_id=ScheduleId(schedule_id),
        )
    except (ServerNotFoundError, ScheduleNotFoundError) as exc:
        raise _not_found() from exc
    return ScheduleResponse.from_entity(schedule)


@router.patch("/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}")
async def update_schedule(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    schedule_id: uuid.UUID,
    body: UpdateScheduleRequest,
    authz: Annotated[
        DeferredAuthz,
        Depends(
            require_deferred_authz(
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[UpdateSchedule, Depends(get_update_schedule)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> ScheduleResponse:
    """Edit a schedule (partial: omitted fields keep their value).

    Requires `schedule:manage` **and** the (immutable) action's own permission —
    the same two-layer, write-time-only gate as create; to run a different
    action, delete and recreate. `warning_steps: []` clears the steps (distinct
    from omitting the field). Supplying `cron` or `interval_seconds` replaces
    the whole cadence (still XOR). `next_run_at` is recomputed when the result
    is enabled and `null` when disabled — disabling is how a still-firing
    schedule is stopped, since permission revocation alone does not stop it.
    """

    authorized = authz.auth_user
    try:
        schedule = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            schedule_id=ScheduleId(schedule_id),
            authorize=authz.authorize,
            name=body.name,
            cron=body.cron,
            interval_seconds=body.interval_seconds,
            timezone=body.timezone,
            enabled=body.enabled,
            command=body.command,
            warning_steps=_warning_inputs(body.warning_steps),
            only_when_running=body.only_when_running,
        )
    except (ServerNotFoundError, ScheduleNotFoundError) as exc:
        raise _not_found() from exc
    except PermissionDeniedError as exc:
        raise _forbidden(exc.permission) from exc
    except ScheduleNameAlreadyExistsError as exc:
        raise _conflict("schedule_name_exists") from exc
    except InvalidScheduleError as exc:
        raise _schedule_unprocessable(exc) from exc
    await _record(
        recorder, ops.SCHEDULE_UPDATE, authorized, community_id, schedule.id.value
    )
    return ScheduleResponse.from_entity(schedule)


@router.delete(
    "/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_schedule(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    schedule_id: uuid.UUID,
    authz: Annotated[
        DeferredAuthz,
        Depends(
            require_deferred_authz(
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[DeleteSchedule, Depends(get_delete_schedule)],
    recorder: Annotated[AuditRecorder, Depends(get_audit_recorder)],
) -> None:
    """Delete a schedule (its run history cascades away with it).

    Requires `schedule:manage` **and** the schedule's action permission (the
    same two-layer, write-time-only gate as create/update).
    """

    authorized = authz.auth_user
    try:
        await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            schedule_id=ScheduleId(schedule_id),
            authorize=authz.authorize,
        )
    except (ServerNotFoundError, ScheduleNotFoundError) as exc:
        raise _not_found() from exc
    except PermissionDeniedError as exc:
        raise _forbidden(exc.permission) from exc
    await _record(recorder, ops.SCHEDULE_DELETE, authorized, community_id, schedule_id)


@router.get(
    "/communities/{community_id}/servers/{server_id}/schedules/{schedule_id}/runs"
)
async def list_schedule_runs(
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    schedule_id: uuid.UUID,
    _authorized: Annotated[
        object,
        Depends(
            require_permission(
                Permission("schedule:read"),
                resource_type=_SERVER_RESOURCE_TYPE,
                resource_id_param="server_id",
            )
        ),
    ],
    use_case: Annotated[ListScheduleRuns, Depends(get_list_schedule_runs)],
) -> list[ScheduleRunResponse]:
    """List a schedule's recorded executions, newest first.

    Requires `schedule:read`. Each run carries the outcome
    (`success`/`failure`/`skipped`/`unknown`) and an optional sanitized `detail`
    note. `unknown` is an action whose result the Worker did not confirm: it may
    have run, or may still take effect.
    """

    try:
        runs = await use_case(
            community_id=CommunityId(community_id),
            server_id=ServerId(server_id),
            schedule_id=ScheduleId(schedule_id),
        )
    except (ServerNotFoundError, ScheduleNotFoundError) as exc:
        raise _not_found() from exc
    return [ScheduleRunResponse.from_entity(run) for run in runs]


async def _record(
    recorder: AuditRecorder,
    operation: str,
    authorized: AuthUser,
    community_id: uuid.UUID,
    target_id: uuid.UUID,
) -> None:
    """Record a successful schedule mutation (FR-AUD-1), fire-after-commit."""

    await recorder.record(
        AuditEvent(
            operation=operation,
            outcome=Outcome.SUCCESS,
            actor_id=authorized.user_id.value,
            community_id=community_id,
            target_type=ops.TARGET_SCHEDULE,
            target_id=target_id,
        )
    )


# Each validation family maps to a distinct 422 reason (issue #1837). The
# subclasses are checked most-specific first; the base ``InvalidScheduleError`` is
# the catch-all for any entity-state invariant not covered above.
_SCHEDULE_422_REASONS: tuple[tuple[type[InvalidScheduleError], str], ...] = (
    (InvalidCronExpressionError, "invalid_cron"),
    (InvalidScheduleCadenceError, "invalid_cadence"),
    (InvalidScheduleTimezoneError, "invalid_timezone"),
    (InvalidScheduleNameError, "invalid_schedule_name"),
    (InvalidSchedulePayloadError, "invalid_payload"),
)


def _schedule_unprocessable(exc: InvalidScheduleError) -> ProblemException:
    for error_type, reason in _SCHEDULE_422_REASONS:
        if isinstance(exc, error_type):
            return _unprocessable(reason)
    return _unprocessable("invalid_schedule")


def _unprocessable(reason: str) -> ProblemException:
    return problem(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)


def _conflict(reason: str) -> ProblemException:
    return problem(status.HTTP_409_CONFLICT, reason)


def _forbidden(permission: str) -> ProblemException:
    # The two-layer write gate denied a specific permission; carry its code in the
    # ``permission`` member so the Web UI can name what is missing (#425/#555).
    return problem(
        status.HTTP_403_FORBIDDEN, "forbidden", extensions={"permission": permission}
    )


def _not_found() -> ProblemException:
    # No-existence-signal posture (Section 6.4): a server/schedule outside this
    # community (or on another server) 404s the same as a wholly unknown one.
    return problem(status.HTTP_404_NOT_FOUND, "not_found")
