"""Endpoint tests for the schedule router (issue #1837).

The HTTP boundary is exercised in-process via FastAPI's TestClient. Most tests
fake the use cases (NFR-TEST-1, no database) to verify the two-layer gate wiring
(non-member -> 404, read-without-permission -> 403), the domain-error -> HTTP
mappings, and that mutations are audited. A second group wires the *real* create
use case against an in-memory unit of work and a keyed permission checker to prove
the two-layer write gate end-to-end: ``schedule:manage`` without the action's own
permission is a 403 (anti-escalation).
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import replace

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    ResourceRef,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_create_schedule,
    get_current_user,
    get_delete_schedule,
    get_list_schedule_runs,
    get_list_schedules,
    get_membership_visibility,
    get_permission_checker,
    get_preview_schedule,
    get_read_schedule,
    get_update_schedule,
)
from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.application.schedules import (
    CreateSchedule,
    PreviewSchedule,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    MAX_CONSOLE_LINE_BYTES,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    InvalidCronExpressionError,
    InvalidSchedulePayloadError,
    InvalidScheduleTimezoneError,
    PermissionDeniedError,
    ScheduleNameAlreadyExistsError,
    ScheduleNotFoundError,
    ServerNotFoundError,
)
from mc_server_dashboard_api.servers.domain.schedule import (
    MAX_CRON_LENGTH,
    MAX_WARNING_MESSAGE_BYTES,
    Cadence,
    Schedule,
    ScheduleAction,
    ScheduleId,
    ScheduleRun,
    ScheduleRunId,
    ScheduleRunOutcome,
    next_interval_run,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import FakeClock, FakeUnitOfWork

_NOW = dt.datetime(2026, 7, 11, 12, 0, tzinfo=dt.timezone.utc)


class _FakeVisibility(MembershipVisibility):
    def __init__(self, *, member: bool) -> None:
        self._member = member

    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return self._member


class _FakeChecker(PermissionChecker):
    def __init__(self, *, allow: bool) -> None:
        self._allow = allow

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return self._allow


class _KeyedChecker(PermissionChecker):
    """Grants only the codes in ``allowed`` (ignoring resource), so a test can
    withhold a single permission and exercise the two-layer write gate."""

    def __init__(self, allowed: set[str]) -> None:
        self._allowed = allowed

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return operation.value in self._allowed


class _RecordingRecorder:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def record(self, event: object) -> None:
        self.events.append(event)


class _FakeUseCase:
    def __init__(self, *, result: object = None, error: Exception | None = None):
        self._result = result
        self._error = error
        self.calls: list[dict[str, object]] = []

    async def __call__(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


def _client(app: object) -> TestClient:
    return enter_client(TestClient(app))  # type: ignore[arg-type]


def _schedule(server: uuid.UUID, *, enabled: bool = True) -> Schedule:
    return Schedule(
        id=ScheduleId.new(),
        server_id=ServerId(server),
        name="nightly",
        action=ScheduleAction.RESTART,
        cadence=Cadence.from_interval(3600),
        enabled=enabled,
        created_at=_NOW,
        updated_at=_NOW,
        next_run_at=_NOW if enabled else None,
    )


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _app(
    *,
    member: bool,
    allow: bool,
    create: _FakeUseCase | None = None,
    read: _FakeUseCase | None = None,
    list_: _FakeUseCase | None = None,
    update: _FakeUseCase | None = None,
    delete: _FakeUseCase | None = None,
    runs: _FakeUseCase | None = None,
    preview: PreviewSchedule | None = None,
    recorder: _RecordingRecorder | None = None,
) -> FastAPI:
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    if create is not None:
        app.dependency_overrides[get_create_schedule] = lambda: create
    if read is not None:
        app.dependency_overrides[get_read_schedule] = lambda: read
    if list_ is not None:
        app.dependency_overrides[get_list_schedules] = lambda: list_
    if update is not None:
        app.dependency_overrides[get_update_schedule] = lambda: update
    if delete is not None:
        app.dependency_overrides[get_delete_schedule] = lambda: delete
    if runs is not None:
        app.dependency_overrides[get_list_schedule_runs] = lambda: runs
    if preview is not None:
        app.dependency_overrides[get_preview_schedule] = lambda: preview
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return app


def _url(
    community: uuid.UUID, server: uuid.UUID, *, schedule: uuid.UUID | None = None
) -> str:
    base = f"/api/communities/{community}/servers/{server}/schedules"
    return base if schedule is None else f"{base}/{schedule}"


def _create_body() -> dict[str, object]:
    return {"name": "nightly", "action": "restart", "interval_seconds": 3600}


# --- Layer-1 membership (non-member -> 404) ---------------------------------


def test_non_member_gets_404_on_create() -> None:
    app = _app(member=False, allow=True, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()), json=_create_body())
    assert resp.status_code == 404


def test_non_member_gets_404_on_list() -> None:
    app = _app(member=False, allow=True, list_=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 404


def test_non_member_gets_404_on_delete() -> None:
    app = _app(member=False, allow=True, delete=_FakeUseCase())
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), schedule=uuid.uuid4()))
    assert resp.status_code == 404


# --- read gate (member without schedule:read -> 403) ------------------------


def test_member_without_read_permission_gets_403_on_list() -> None:
    app = _app(member=True, allow=False, list_=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 403


def test_member_without_read_permission_gets_403_on_runs() -> None:
    app = _app(member=True, allow=False, runs=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), schedule=uuid.uuid4()) + "/runs")
    assert resp.status_code == 403


# --- error mappings ---------------------------------------------------------


def test_create_on_missing_server_is_404() -> None:
    app = _app(
        member=True, allow=True, create=_FakeUseCase(error=ServerNotFoundError("x"))
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()), json=_create_body())
    assert resp.status_code == 404


def test_create_duplicate_name_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=ScheduleNameAlreadyExistsError("nightly")),
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()), json=_create_body())
    assert resp.status_code == 409
    assert resp.json()["reason"] == "schedule_name_exists"


@pytest.mark.parametrize(
    "route",
    [
        pytest.param("create", id="create-schedule-route"),
        pytest.param("preview", id="preview-schedule-route"),
    ],
)
def test_malformed_cron_is_422(route: str) -> None:
    if route == "create":
        app = _app(
            member=True,
            allow=True,
            create=_FakeUseCase(error=InvalidCronExpressionError("bad")),
        )
        url = _url(uuid.uuid4(), uuid.uuid4())
        body = _create_body()
    else:
        app = _app(member=True, allow=True, preview=_preview_use_case())
        url = _preview_url(uuid.uuid4(), uuid.uuid4())
        body = {"cron": "not valid"}

    client = _client(app)
    resp = client.post(url, json=body)
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_cron"


def test_create_invalid_payload_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=InvalidSchedulePayloadError("bad")),
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()), json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_payload"


def test_create_invalid_timezone_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=InvalidScheduleTimezoneError("Mars/Olympus")),
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()), json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_timezone"


def test_create_permission_denied_is_403_with_permission_member() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=PermissionDeniedError("server:command")),
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()), json=_create_body())
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "forbidden"
    assert body["permission"] == "server:command"


def test_read_missing_schedule_is_404() -> None:
    app = _app(
        member=True, allow=True, read=_FakeUseCase(error=ScheduleNotFoundError("x"))
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), schedule=uuid.uuid4()))
    assert resp.status_code == 404


def test_update_missing_schedule_is_404() -> None:
    app = _app(
        member=True, allow=True, update=_FakeUseCase(error=ScheduleNotFoundError("x"))
    )
    client = _client(app)
    resp = client.patch(
        _url(uuid.uuid4(), uuid.uuid4(), schedule=uuid.uuid4()), json={"enabled": False}
    )
    assert resp.status_code == 404


def test_runs_missing_schedule_is_404() -> None:
    app = _app(
        member=True, allow=True, runs=_FakeUseCase(error=ScheduleNotFoundError("x"))
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), schedule=uuid.uuid4()) + "/runs")
    assert resp.status_code == 404


def test_runs_report_an_unknown_outcome() -> None:
    # Issue #3660: an action the Worker did not answer in time may still have run,
    # and the run history says so instead of calling it a failure.
    run = ScheduleRun(
        id=ScheduleRunId.new(),
        schedule_id=ScheduleId.new(),
        started_at=_NOW,
        finished_at=_NOW,
        outcome=ScheduleRunOutcome.UNKNOWN,
        detail="worker timed out",
    )
    app = _app(member=True, allow=True, runs=_FakeUseCase(result=[run]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), schedule=uuid.uuid4()) + "/runs")
    assert resp.status_code == 200
    assert [(r["outcome"], r["detail"]) for r in resp.json()] == [
        ("unknown", "worker timed out")
    ]


def test_openapi_enumerates_every_run_outcome() -> None:
    schemas = _shared_app.openapi()["components"]["schemas"]
    assert schemas["ScheduleRunResponse"]["properties"]["outcome"] == {
        "$ref": "#/components/schemas/ScheduleRunOutcome"
    }
    assert schemas["ScheduleRunOutcome"]["enum"] == [
        "success",
        "failure",
        "skipped",
        "unknown",
    ]


# --- happy paths + audit ----------------------------------------------------


def test_create_returns_201_and_audits() -> None:
    community = uuid.uuid4()
    server = uuid.uuid4()
    recorder = _RecordingRecorder()
    schedule = _schedule(server)
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(result=schedule),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(_url(community, server), json=_create_body())
    assert resp.status_code == 201
    assert resp.json()["action"] == "restart"
    assert len(recorder.events) == 1


def test_create_forwards_only_when_running_to_the_use_case() -> None:
    # Issue #2236: the backup-only flag rides the create body; omitted, it is
    # forwarded as None so the domain applies the backup default.
    server = uuid.uuid4()
    create = _FakeUseCase(result=_schedule(server))
    app = _app(member=True, allow=True, create=create, recorder=_RecordingRecorder())
    client = _client(app)
    backup = {"name": "nightly", "action": "backup", "cron": "0 3 * * *"}
    client.post(_url(uuid.uuid4(), server), json={**backup, "only_when_running": False})
    client.post(_url(uuid.uuid4(), server), json=backup)
    assert [call["only_when_running"] for call in create.calls] == [False, None]


def test_update_forwards_only_when_running_to_the_use_case() -> None:
    server = uuid.uuid4()
    update = _FakeUseCase(result=_schedule(server))
    app = _app(member=True, allow=True, update=update, recorder=_RecordingRecorder())
    client = _client(app)
    url = _url(uuid.uuid4(), server, schedule=uuid.uuid4())
    client.patch(url, json={"only_when_running": True})
    client.patch(url, json={"enabled": False})
    assert [call["only_when_running"] for call in update.calls] == [True, None]


def test_response_reports_only_when_running_for_backup_only() -> None:
    server = uuid.uuid4()
    backup = replace(
        _schedule(server), action=ScheduleAction.BACKUP, only_when_running=False
    )
    app = _app(member=True, allow=True, list_=_FakeUseCase(result=[backup]))
    client = _client(app)
    assert client.get(_url(uuid.uuid4(), server)).json()[0]["only_when_running"] is (
        False
    )
    app = _app(member=True, allow=True, list_=_FakeUseCase(result=[_schedule(server)]))
    client = _client(app)
    assert client.get(_url(uuid.uuid4(), server)).json()[0]["only_when_running"] is (
        None
    )


def test_read_disabled_schedule_reports_null_next_run() -> None:
    server = uuid.uuid4()
    schedule = _schedule(server, enabled=False)
    app = _app(member=True, allow=True, read=_FakeUseCase(result=schedule))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), server, schedule=uuid.uuid4()))
    assert resp.status_code == 200
    assert resp.json()["next_run_at"] is None


def test_delete_returns_204_and_audits() -> None:
    recorder = _RecordingRecorder()
    app = _app(member=True, allow=True, delete=_FakeUseCase(), recorder=recorder)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), schedule=uuid.uuid4()))
    assert resp.status_code == 204
    assert len(recorder.events) == 1


# --- full-stack two-layer write gate (real use case) ------------------------


def _server(community: uuid.UUID, server: uuid.UUID) -> Server:
    return Server(
        id=ServerId(server),
        community_id=ServersCommunityId(community),
        name=ServerName("srv"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _real_create_app(
    *, allowed: set[str], recorder: _RecordingRecorder | None = None
) -> tuple[FastAPI, uuid.UUID, uuid.UUID]:
    community = uuid.uuid4()
    server = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community, server))
    real = CreateSchedule(
        uow=uow, clock=FakeClock(_NOW), calculator=CronsimNextRunCalculator()
    )
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=True
    )
    app.dependency_overrides[get_permission_checker] = lambda: _KeyedChecker(allowed)
    app.dependency_overrides[get_create_schedule] = lambda: real
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return app, community, server


def test_manage_without_server_command_cannot_create_command_schedule() -> None:
    # The acceptance criterion: schedule:manage but not server:command -> 403.
    app, community, server = _real_create_app(allowed={"schedule:manage"})
    client = _client(app)
    resp = client.post(
        _url(community, server),
        json={
            "name": "broadcast",
            "action": "command",
            "command": "say hi",
            "interval_seconds": 3600,
        },
    )
    assert resp.status_code == 403
    assert resp.json()["permission"] == "server:command"


def test_full_authorization_creates_command_schedule() -> None:
    recorder = _RecordingRecorder()
    app, community, server = _real_create_app(
        allowed={"schedule:manage", "server:command"}, recorder=recorder
    )
    client = _client(app)
    resp = client.post(
        _url(community, server),
        json={
            "name": "broadcast",
            "action": "command",
            "command": "say hi",
            "interval_seconds": 3600,
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["action"] == "command"
    assert body["command"] == "say hi"
    assert body["next_run_at"] is not None
    assert len(recorder.events) == 1


# --- preview endpoint (issue #1867) ------------------------------------------

_PREVIEW_URL_TEMPLATE = (
    "/api/communities/{community}/servers/{server}/schedules/preview"
)


def _preview_url(community: uuid.UUID, server: uuid.UUID) -> str:
    return _PREVIEW_URL_TEMPLATE.format(community=community, server=server)


def _preview_use_case() -> PreviewSchedule:
    return PreviewSchedule(clock=FakeClock(_NOW), calculator=CronsimNextRunCalculator())


def test_preview_cron_returns_5_datetimes() -> None:
    app = _app(member=True, allow=True, preview=_preview_use_case())
    client = _client(app)
    resp = client.post(
        _preview_url(uuid.uuid4(), uuid.uuid4()),
        json={"cron": "0 4 * * *", "timezone": "UTC"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["next_runs"]) == 5
    # All entries must be ISO datetime strings.
    for entry in body["next_runs"]:
        assert isinstance(entry, str)
        assert "T" in entry


# 15:37 UTC is off the 30-minute grid, so a list counted from ``now``
# (``now + k * interval``) cannot pass for the grid (issue #4796).
_OFF_GRID_NOW = dt.datetime(2026, 12, 9, 15, 37, tzinfo=dt.timezone.utc)


def _preview_runs(body: dict[str, object]) -> list[dt.datetime]:
    preview = PreviewSchedule(
        clock=FakeClock(_OFF_GRID_NOW), calculator=CronsimNextRunCalculator()
    )
    app = _app(member=True, allow=True, preview=preview)
    resp = _client(app).post(_preview_url(uuid.uuid4(), uuid.uuid4()), json=body)
    assert resp.status_code == 200, resp.text
    return [dt.datetime.fromisoformat(run) for run in resp.json()["next_runs"]]


def test_preview_interval_lists_the_epoch_grid() -> None:
    assert _preview_runs({"interval_seconds": 1800}) == [
        dt.datetime(2026, 12, 9, hour, minute, tzinfo=dt.timezone.utc)
        for hour, minute in ((16, 0), (16, 30), (17, 0), (17, 30), (18, 0))
    ]


def test_preview_interval_with_schedule_id_lists_that_schedules_runs() -> None:
    schedule_id = ScheduleId(uuid.UUID(int=1))
    expected: list[dt.datetime] = []
    after = _OFF_GRID_NOW
    for _ in range(5):
        after = next_interval_run(schedule_id, interval_seconds=1800, after=after)
        expected.append(after)

    runs = _preview_runs(
        {"interval_seconds": 1800, "schedule_id": str(schedule_id.value)}
    )

    assert runs == expected


def test_preview_no_cadence_is_422() -> None:
    app = _app(member=True, allow=True, preview=_preview_use_case())
    client = _client(app)
    resp = client.post(
        _preview_url(uuid.uuid4(), uuid.uuid4()),
        json={},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_cadence"


def test_preview_non_member_gets_404() -> None:
    app = _app(member=False, allow=True, preview=_preview_use_case())
    client = _client(app)
    resp = client.post(
        _preview_url(uuid.uuid4(), uuid.uuid4()),
        json={"cron": "0 4 * * *"},
    )
    assert resp.status_code == 404


def test_preview_member_without_read_permission_gets_403() -> None:
    app = _app(member=True, allow=False, preview=_preview_use_case())
    client = _client(app)
    resp = client.post(
        _preview_url(uuid.uuid4(), uuid.uuid4()),
        json={"cron": "0 4 * * *"},
    )
    assert resp.status_code == 403


# --- console line bound (issue #3363) ---------------------------------------
#
# A schedule's command, and a warning step's message (broadcast as
# ``say <message>``), become console lines when they run, so both are held to
# the console line's byte limit when they are written.

# Three bytes per character.
_WIDE = "あ"


def _validation_problem(loc: list[object], limit: int, *, in_bytes: bool) -> object:
    unit = "bytes in UTF-8" if in_bytes else "characters"
    return {
        "type": "urn:mcsd:error:validation_error",
        "title": "Unprocessable Content",
        "status": 422,
        "reason": "validation_error",
        "errors": [
            {
                "type": "string_too_long",
                "loc": loc,
                "msg": f"String should have at most {limit} {unit}",
            }
        ],
    }


def _command_body(command: str) -> dict[str, object]:
    return {
        "name": "broadcast",
        "action": "command",
        "command": command,
        "interval_seconds": 3600,
    }


@pytest.mark.parametrize(
    "command",
    [
        "a" * MAX_CONSOLE_LINE_BYTES,
        _WIDE * (MAX_CONSOLE_LINE_BYTES // 3),
    ],
    ids=["ascii", "multi-byte"],
)
def test_schedule_command_at_the_limit_is_accepted(command: str) -> None:
    server = uuid.uuid4()
    create = _FakeUseCase(result=_schedule(server))
    update = _FakeUseCase(result=_schedule(server))
    app = _app(
        member=True,
        allow=True,
        create=create,
        update=update,
        recorder=_RecordingRecorder(),
    )
    client = _client(app)

    created = client.post(_url(uuid.uuid4(), server), json=_command_body(command))
    updated = client.patch(
        _url(uuid.uuid4(), server, schedule=uuid.uuid4()), json={"command": command}
    )

    assert (created.status_code, updated.status_code) == (201, 200)
    assert create.calls[0]["command"] == command
    assert update.calls[0]["command"] == command


@pytest.mark.parametrize(
    ("command", "in_bytes"),
    [
        ("a" * (MAX_CONSOLE_LINE_BYTES + 1), False),
        (_WIDE * (MAX_CONSOLE_LINE_BYTES // 3 + 1), True),
    ],
    ids=["one-character-over", "under-in-characters-over-in-bytes"],
)
def test_schedule_command_past_the_limit_is_422(command: str, in_bytes: bool) -> None:
    server = uuid.uuid4()
    create = _FakeUseCase(result=_schedule(server))
    update = _FakeUseCase(result=_schedule(server))
    app = _app(
        member=True,
        allow=True,
        create=create,
        update=update,
        recorder=_RecordingRecorder(),
    )
    client = _client(app)

    created = client.post(_url(uuid.uuid4(), server), json=_command_body(command))
    updated = client.patch(
        _url(uuid.uuid4(), server, schedule=uuid.uuid4()), json={"command": command}
    )

    expected = _validation_problem(
        ["body", "command"], MAX_CONSOLE_LINE_BYTES, in_bytes=in_bytes
    )
    assert (created.status_code, updated.status_code) == (422, 422)
    assert created.json() == expected
    assert updated.json() == expected
    assert create.calls == [] and update.calls == []


def _warning_body(message: str) -> dict[str, object]:
    return {
        **_create_body(),
        "warning_steps": [{"offset_minutes": 5, "message": message}],
    }


@pytest.mark.parametrize(
    "message",
    [
        "a" * MAX_WARNING_MESSAGE_BYTES,
        _WIDE * (MAX_WARNING_MESSAGE_BYTES // 3)
        + "a" * (MAX_WARNING_MESSAGE_BYTES % 3),
    ],
    ids=["ascii", "multi-byte"],
)
def test_warning_message_at_the_limit_is_accepted(message: str) -> None:
    # The broadcast line ``say <message>`` is then exactly the console limit.
    assert len(f"say {message}".encode()) == MAX_CONSOLE_LINE_BYTES
    server = uuid.uuid4()
    create = _FakeUseCase(result=_schedule(server))
    app = _app(member=True, allow=True, create=create, recorder=_RecordingRecorder())
    client = _client(app)

    resp = client.post(_url(uuid.uuid4(), server), json=_warning_body(message))

    assert resp.status_code == 201
    assert create.calls[0]["warning_steps"] == [(5, message)]


@pytest.mark.parametrize(
    ("message", "in_bytes"),
    [
        ("a" * (MAX_WARNING_MESSAGE_BYTES + 1), False),
        (_WIDE * (MAX_WARNING_MESSAGE_BYTES // 3 + 1), True),
    ],
    ids=["one-character-over", "under-in-characters-over-in-bytes"],
)
def test_warning_message_past_the_limit_is_422(message: str, in_bytes: bool) -> None:
    server = uuid.uuid4()
    create = _FakeUseCase(result=_schedule(server))
    app = _app(member=True, allow=True, create=create, recorder=_RecordingRecorder())
    client = _client(app)

    resp = client.post(_url(uuid.uuid4(), server), json=_warning_body(message))

    assert resp.status_code == 422
    assert resp.json() == _validation_problem(
        ["body", "warning_steps", 0, "message"],
        MAX_WARNING_MESSAGE_BYTES,
        in_bytes=in_bytes,
    )
    assert create.calls == []


# --- cron length bound (issue #5095) -----------------------------------------
#
# A cron is parsed on the event loop, so a request's cron is held to
# ``MAX_CRON_LENGTH`` characters before any use case parses it.


def _cron_of(length: int) -> str:
    """A cron that parses, of ``length`` characters: a zero-padded minute."""

    return "0" * (length - len(" * * * *")) + " * * * *"


def _cron_requests(
    cron: str,
) -> tuple[_FakeUseCase, _FakeUseCase, list[httpx2.Response]]:
    """Create, edit and preview with ``cron``: the fake create and update use
    cases, and the three responses."""

    server = uuid.uuid4()
    create = _FakeUseCase(result=_schedule(server))
    update = _FakeUseCase(result=_schedule(server))
    app = _app(
        member=True,
        allow=True,
        create=create,
        update=update,
        preview=_preview_use_case(),
        recorder=_RecordingRecorder(),
    )
    client = _client(app)
    responses = [
        client.post(
            _url(uuid.uuid4(), server),
            json={"name": "nightly", "action": "restart", "cron": cron},
        ),
        client.patch(
            _url(uuid.uuid4(), server, schedule=uuid.uuid4()), json={"cron": cron}
        ),
        client.post(_preview_url(uuid.uuid4(), server), json={"cron": cron}),
    ]
    return create, update, responses


def test_schedule_cron_at_the_limit_is_accepted() -> None:
    cron = _cron_of(MAX_CRON_LENGTH)

    create, update, responses = _cron_requests(cron)

    assert [r.status_code for r in responses] == [201, 200, 200]
    assert create.calls[0]["cron"] == cron
    assert update.calls[0]["cron"] == cron


def test_schedule_cron_past_the_limit_is_422() -> None:
    create, update, responses = _cron_requests(_cron_of(MAX_CRON_LENGTH + 1))

    expected = _validation_problem(["body", "cron"], MAX_CRON_LENGTH, in_bytes=False)
    assert [r.json() for r in responses] == [expected] * 3
    # Refused before a use case, the only thing that parses the cron.
    assert create.calls == [] and update.calls == []
