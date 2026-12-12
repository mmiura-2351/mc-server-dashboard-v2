"""Endpoint tests for the real-time events WebSocket (Section 6.13, FR-MON-1..4).

Exercised in-process via FastAPI's TestClient with the auth/authorization Ports,
the server-ownership lookup, and the real-time bus faked (NFR-TEST-1, no DB / no
gRPC). Verifies the WebSocket handshake honours the two-layer gate *before* the
upgrade (Layer-1 no-existence-signal posture preserved), that frames flow for all
three streams, that ``?streams=`` filters, that a slow consumer gets a gap frame,
and that a client disconnect cleans up its subscription (no leak).
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import NoReturn

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mc_server_dashboard_api import dependencies as dependencies_module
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
from mc_server_dashboard_api.core.adapters.database import create_engine
from mc_server_dashboard_api.dependencies import (
    WsHandshakeDeadline,
    _build_token_service,
    get_current_user_ws,
    get_membership_visibility,
    get_permission_checker,
    get_read_server,
    get_real_time_events,
    get_ws_handshake_deadline,
    get_ws_reauthentication,
)
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.fleet.domain.real_time_events import (
    EventStream,
    RealTimeEvent,
    RealTimeEvents,
    notification_event,
)
from mc_server_dashboard_api.identity.adapters.clock import SystemClock
from mc_server_dashboard_api.identity.application.authenticate_request import (
    Authentication,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.domain.errors import ServerNotFoundError
from mc_server_dashboard_api.servers.domain.value_objects import (
    CrashReason,
    DesiredState,
    FinalSnapshotFailure,
    FinalSnapshotRefusal,
    MissingRegionDirectory,
    ObservedState,
    WorkerId,
    WorkingSetCondition,
    WorkingSetConditionReason,
)
from tests.client_utils import enter_client
from tests.core.fakes import server_error
from tests.fleet.conftest import publish_burst_on_app_loop, publish_on_app_loop
from tests.identity.fakes import make_authentication, make_user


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


@dataclass(frozen=True)
class _FakeServer:
    """The slice of the ``Server`` entity the endpoint reads (states, assignment)."""

    observed_state: ObservedState
    desired_state: DesiredState
    assigned_worker_id: WorkerId | None
    crash_reason: CrashReason | None = None
    crash_detail: str | None = None
    not_restarted: bool = False
    final_snapshot_refusal: FinalSnapshotRefusal | None = None
    final_snapshot_failure: FinalSnapshotFailure | None = None
    working_set_condition: WorkingSetCondition | None = None
    backup_retention: dict[str, int] | None = None
    creation_incomplete: bool = False
    working_set_torn_worker_id: WorkerId | None = None

    def crash_not_restarted(self) -> bool:
        return self.not_restarted


class _FakeReadServer:
    """Stands in for ReadServer: the ownership check and the snapshot read.

    ``found`` decides the ownership check (cross-community -> not found); a found
    server reports ``state`` as its observed state, ``desired`` as its desired
    state, ``assigned`` as its Worker, ``crash`` as its last crash's reason
    and detail, ``refusal`` as its final-snapshot refusal, ``condition`` as
    its working-set condition, ``retention`` as its backup retention policy
    ``creation_incomplete`` as whether its creation has yet to finish and
    ``torn`` as the Worker that holds its working set torn, which the
    on-subscribe snapshot frame carries (#1795, #3428, #3818, #3281, #4054,
    #900, #4169, #4068, #3204).
    """

    def __init__(
        self,
        *,
        found: bool,
        state: ObservedState = ObservedState.RUNNING,
        desired: DesiredState = DesiredState.RUNNING,
        assigned: WorkerId | None = None,
        crash: tuple[CrashReason | None, str | None] = (None, None),
        not_restarted: bool = False,
        refusal: FinalSnapshotRefusal | None = None,
        condition: WorkingSetCondition | None = None,
        retention: dict[str, int] | None = None,
        creation_incomplete: bool = False,
        torn: WorkerId | None = None,
    ) -> None:
        self._found = found
        self.state = state
        self.desired = desired
        self.assigned = assigned
        self.crash = crash
        self.not_restarted = not_restarted
        self.refusal = refusal
        self.condition = condition
        self.retention = retention
        self.creation_incomplete = creation_incomplete
        self.torn = torn

    async def __call__(self, **_kwargs: object) -> object:
        if not self._found:
            raise ServerNotFoundError("x")
        return _FakeServer(
            observed_state=self.state,
            desired_state=self.desired,
            assigned_worker_id=self.assigned,
            crash_reason=self.crash[0],
            crash_detail=self.crash[1],
            not_restarted=self.not_restarted,
            final_snapshot_refusal=self.refusal,
            working_set_condition=self.condition,
            backup_retention=self.retention,
            creation_incomplete=self.creation_incomplete,
            working_set_torn_worker_id=self.torn,
        )


class _Account:
    """The account behind a socket, as each re-authentication finds it (#3227).

    Stands in for the per-request user load REST performs: ``None`` once the
    account is deactivated, else the account's current row.
    """

    def __init__(self, user: User) -> None:
        self.user: User | None = user

    def deactivate(self) -> None:
        self.user = None

    async def __call__(self) -> Authentication | None:
        return None if self.user is None else make_authentication(self.user)


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _app(
    *,
    member: bool = True,
    allow: bool = True,
    found: bool = True,
    authenticated: bool = True,
    expires_in: dt.timedelta = dt.timedelta(hours=1),
    bus: RealTimeEvents | None = None,
    read_server: object | None = None,
) -> object:
    # Reuse the per-worker shared app; clear overrides on entry so a helper called
    # twice in one test starts clean (the shared_app wrapper clears between tests).
    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user()

    def _user_or_none() -> object | None:
        if not authenticated:
            return None
        return make_authentication(user, expires_in=expires_in)

    app.dependency_overrides[get_current_user_ws] = _user_or_none
    app.dependency_overrides[get_ws_reauthentication] = lambda: _Account(user)
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    app.dependency_overrides[get_read_server] = lambda: (
        read_server if read_server is not None else _FakeReadServer(found=found)
    )
    if bus is not None:
        app.dependency_overrides[get_real_time_events] = lambda: bus
    return app


def _client(app: object) -> TestClient:
    return enter_client(TestClient(app))  # type: ignore[arg-type]


def _url(
    community: uuid.UUID, server: uuid.UUID, streams: str = "status,log,metrics"
) -> str:
    return f"/api/communities/{community}/servers/{server}/events?streams={streams}"


def _skip_snapshot(ws: object) -> None:
    """Consume the status snapshot every STATUS subscription opens with (#1795).

    The snapshot is sent only after the subscription is registered, so receiving
    it is also the barrier after which a publish is guaranteed to be delivered.
    """

    assert ws.receive_json()["stream"] == "snapshot"  # type: ignore[attr-defined]


# --- auth / authorization before the upgrade -------------------------------


def _assert_rejected(app: object, code: int) -> None:
    # A pre-accept close surfaces in the TestClient at connect time (the upgrade
    # never completes), so the handshake never reaches the client as accepted.
    client = _client(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(uuid.uuid4(), uuid.uuid4())):
            pass
    assert exc.value.code == code


def test_unauthenticated_is_closed_before_accept() -> None:
    _assert_rejected(_app(authenticated=False), 4401)


def test_non_member_gets_no_existence_signal() -> None:
    _assert_rejected(_app(member=False), 4404)


def test_member_without_permission_is_closed() -> None:
    _assert_rejected(_app(member=True, allow=False), 4403)


def test_cross_community_server_gets_same_404_as_unknown() -> None:
    _assert_rejected(_app(member=True, allow=True, found=False), 4404)


# --- end-to-end frame flow -------------------------------------------------


def test_status_event_is_delivered_as_a_frame() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(
                stream=EventStream.STATUS, payload={"state": "running"}
            ),
        )
        frame = ws.receive_json()
    assert frame["stream"] == "status"
    assert frame["payload"] == {"state": "running"}
    assert "ts" in frame


def test_log_and_metrics_events_are_delivered() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(stream=EventStream.LOG, payload={"line": "hi"}),
        )
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(stream=EventStream.METRICS, payload={"cpu_millis": 1}),
        )
        log = ws.receive_json()
        metrics = ws.receive_json()
    assert log["stream"] == "log"
    assert metrics["stream"] == "metrics"


def test_streams_query_filters_delivered_events() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server, streams="status")) as ws:
        _skip_snapshot(ws)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(stream=EventStream.LOG, payload={"line": "x"}),
        )
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(
                stream=EventStream.STATUS, payload={"state": "running"}
            ),
        )
        frame = ws.receive_json()
    # The LOG event was filtered; the first frame is the STATUS event.
    assert frame["stream"] == "status"


def test_notification_stream_is_subscribable_and_delivered() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(
        _url(community, server, streams="notification")
    ) as ws:
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=notification_event(
                kind="schedule_failed",
                action="restart",
                outcome="failure",
                detail="worker unavailable",
            ),
        )
        frame = ws.receive_json()
    assert frame["stream"] == "notification"
    assert frame["payload"] == {
        "kind": "schedule_failed",
        "action": "restart",
        "outcome": "failure",
        "detail": "worker unavailable",
    }
    assert "ts" in frame


def test_slow_consumer_receives_a_gap_frame_then_a_fresh_snapshot() -> None:
    # The dropped status frames are never replayed, so the gap is followed by a
    # fresh snapshot (#1795), which supersedes the retained status frames.
    bus = InProcessRealTimeEvents(max_queue=1)
    community, server = uuid.uuid4(), uuid.uuid4()
    read_server = _FakeReadServer(found=True, state=ObservedState.STARTING)
    app = _app(bus=bus, read_server=read_server)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        read_server.state = ObservedState.RUNNING
        publish_burst_on_app_loop(
            client,
            bus,
            server_id=str(server),
            events=[
                RealTimeEvent(stream=EventStream.STATUS, payload={"state": str(i)})
                for i in range(3)
            ],
        )
        first = ws.receive_json()
        second = ws.receive_json()
        # The retained status frames predate the snapshot and are superseded
        # by it; live delivery resumes with the next transition.
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(stream=EventStream.STATUS, payload={"state": "3"}),
        )
        third = ws.receive_json()
    assert first["stream"] == "gap"
    assert second["stream"] == "snapshot"
    assert second["payload"] == {
        "state": "running",
        "desired_state": "running",
        "assigned_worker_id": None,
        "crash_reason": None,
        "crash_detail": None,
        "crash_not_restarted": False,
        "final_snapshot_refusal": None,
        "final_snapshot_failure": None,
        "final_snapshot_failed_worker_id": None,
        "working_set_condition": None,
        "backup_retention": None,
        "creation_incomplete": False,
        "working_set_torn_worker_id": None,
        "has_enabled_backup_schedule": False,
    }
    assert third["payload"] == {"state": "3"}


def _drain_until_log(ws: object, line: str) -> list[dict[str, object]]:
    """Receive frames up to and including the log frame carrying ``line``."""

    frames: list[dict[str, object]] = []
    while True:
        frame = ws.receive_json()  # type: ignore[attr-defined]
        frames.append(frame)
        if frame["stream"] == "log" and frame["payload"] == {"line": line}:
            return frames


def _final_state(frames: list[dict[str, object]]) -> object:
    """The state a client holds after applying every status/snapshot frame."""

    states = [
        frame["payload"]["state"]  # type: ignore[index]
        for frame in frames
        if frame["stream"] in ("status", "snapshot")
    ]
    return states[-1]


def test_buffered_status_older_than_the_post_gap_snapshot_is_discarded() -> None:
    """A retained status frame must not undo the snapshot that superseded it.

    ``running`` is published and still buffered when a later write persists
    ``unknown``. The overflow's post-gap snapshot reads ``unknown``; delivering
    the older buffered ``running`` after it would roll the client back to a
    state the snapshot had already superseded. The later write's own frame is
    left out so that the discard alone decides the outcome.
    """

    bus = InProcessRealTimeEvents(max_queue=2)
    community, server = uuid.uuid4(), uuid.uuid4()
    read_server = _FakeReadServer(found=True, state=ObservedState.RUNNING)
    app = _app(bus=bus, read_server=read_server)
    client = _client(app)
    with client.websocket_connect(_url(community, server, "status,log")) as ws:
        _skip_snapshot(ws)
        # The later write, as the snapshot read will see it. The snapshot is
        # read only once the burst below has overflowed the buffer.
        read_server.state = ObservedState.UNKNOWN
        running = RealTimeEvent(stream=EventStream.STATUS, payload={"state": "running"})
        publish_burst_on_app_loop(
            client,
            bus,
            server_id=str(server),
            events=[
                running,
                running,
                RealTimeEvent(stream=EventStream.LOG, payload={"line": "end"}),
            ],
        )
        frames = _drain_until_log(ws, "end")
    assert "gap" in [frame["stream"] for frame in frames]
    assert _final_state(frames) == "unknown"


def test_buffered_metrics_older_than_the_post_gap_snapshot_are_discarded() -> None:
    """A retained sample must not follow the snapshot that put the server at rest.

    The burst overflows, so its ``stopping`` is dropped and the post-gap
    snapshot reads ``stopped``. The sample, taken while the server still ran,
    was buffered before that read: delivered after the snapshot, it would
    show the stopped server's last running numbers (#4808). The log line is
    no state the snapshot sets, so it is still delivered.
    """

    bus = InProcessRealTimeEvents(max_queue=3)
    community, server = uuid.uuid4(), uuid.uuid4()
    read_server = _FakeReadServer(found=True, state=ObservedState.RUNNING)
    app = _app(bus=bus, read_server=read_server)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        read_server.state = ObservedState.STOPPED
        read_server.desired = DesiredState.STOPPED
        publish_burst_on_app_loop(
            client,
            bus,
            server_id=str(server),
            events=[
                RealTimeEvent(stream=EventStream.STATUS, payload={"state": "stopping"}),
                RealTimeEvent(
                    stream=EventStream.METRICS,
                    payload={"cpu_millis": 900, "memory_bytes": 1, "player_count": 5},
                ),
                RealTimeEvent(stream=EventStream.STATUS, payload={"state": "stopped"}),
                RealTimeEvent(stream=EventStream.LOG, payload={"line": "end"}),
            ],
        )
        frames = _drain_until_log(ws, "end")
    assert [frame["stream"] for frame in frames] == ["gap", "snapshot", "log"]
    assert frames[1]["payload"]["state"] == "stopped"  # type: ignore[index]


def test_gap_that_dropped_no_status_reads_no_snapshot() -> None:
    """A log flood overflowing a slow client must not cost a DB read per gap.

    The dropped events are all log lines: the client missed no status, so the
    gap needs no fresh snapshot, and the server is read only for the authz
    gate and the subscribe snapshot.
    """

    bus = InProcessRealTimeEvents(max_queue=2)
    community, server = uuid.uuid4(), uuid.uuid4()

    class _CountingReadServer(_FakeReadServer):
        reads = 0

        async def __call__(self, **kwargs: object) -> object:
            self.reads += 1
            return await super().__call__(**kwargs)

    read_server = _CountingReadServer(found=True)
    app = _app(bus=bus, read_server=read_server)
    client = _client(app)
    with client.websocket_connect(_url(community, server, "status,log")) as ws:
        _skip_snapshot(ws)
        publish_burst_on_app_loop(
            client,
            bus,
            server_id=str(server),
            events=[
                RealTimeEvent(stream=EventStream.LOG, payload={"line": str(i)})
                for i in range(20)
            ],
        )
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(stream=EventStream.LOG, payload={"line": "end"}),
        )
        frames = _drain_until_log(ws, "end")
    streams = [frame["stream"] for frame in frames]
    assert "gap" in streams
    assert "snapshot" not in streams
    assert read_server.reads == 2  # the authz gate + the subscribe snapshot


def test_gap_on_a_stream_without_status_sends_no_snapshot() -> None:
    bus = InProcessRealTimeEvents(max_queue=1)
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server, streams="log")) as ws:
        _await_subscribers(bus, str(server), 1)
        publish_burst_on_app_loop(
            client,
            bus,
            server_id=str(server),
            events=[
                RealTimeEvent(stream=EventStream.LOG, payload={"line": str(i)})
                for i in range(3)
            ],
        )
        first = ws.receive_json()
        second = ws.receive_json()
    assert first["stream"] == "gap"
    assert second["payload"] == {"line": "2"}


# --- status snapshot on subscribe (#1795) ----------------------------------


def _await_subscribers(bus: InProcessRealTimeEvents, server: str, count: int) -> None:
    for _ in range(100):
        if bus.subscriber_count(server) == count:
            break
        time.sleep(0.01)
    assert bus.subscriber_count(server) == count


def test_status_subscription_opens_with_a_snapshot_of_the_states_and_worker() -> None:
    # The desired state (#3428), the assigned Worker (#3818), the last crash
    # (#3281), the final-snapshot refusal (#4054), the working-set condition
    # (#900), the backup retention policy (#4169) and whether the creation has
    # yet to finish (#4068) ride the snapshot beside the observed state, so a
    # client that missed an intent change, a release, the crash's own frame,
    # the refusal's, the condition's, the policy's or the creation's end
    # converges on it too.
    bus = InProcessRealTimeEvents()
    community, server, worker = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    read_server = _FakeReadServer(
        found=True,
        state=ObservedState.CRASHED,
        desired=DesiredState.STOPPED,
        assigned=WorkerId(worker),
        crash=(CrashReason.FORGE_INSTALL_OUT_OF_MEMORY, "installer ran out of memory"),
        not_restarted=True,
        refusal=FinalSnapshotRefusal.UNAVAILABLE,
        condition=WorkingSetCondition(
            reason=WorkingSetConditionReason.INCOMPLETE,
            affected_count=1,
            directories=(
                MissingRegionDirectory(
                    directory="world/region", missing=("r.0.1.mca",)
                ),
            ),
            truncated=False,
        ),
        retention={"keep_last": 7},
        creation_incomplete=True,
        torn=WorkerId(worker),
    )
    app = _app(bus=bus, read_server=read_server)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        frame = ws.receive_json()
    assert frame["stream"] == "snapshot"
    assert frame["payload"] == {
        "state": "crashed",
        "desired_state": "stopped",
        "assigned_worker_id": str(worker),
        "crash_reason": "forge_install_out_of_memory",
        "crash_detail": "installer ran out of memory",
        "crash_not_restarted": True,
        "final_snapshot_refusal": "unavailable",
        "final_snapshot_failure": None,
        "final_snapshot_failed_worker_id": None,
        "working_set_condition": {
            "reason": "working_set_incomplete",
            "affected_count": 1,
            "directories": [{"directory": "world/region", "missing": ["r.0.1.mca"]}],
            "truncated": False,
        },
        "backup_retention": {"keep_last": 7},
        "creation_incomplete": True,
        "working_set_torn_worker_id": str(worker),
        "has_enabled_backup_schedule": False,
    }
    assert frame["ts"].endswith("Z")


def test_snapshot_wire_text_is_the_compact_frame_shape() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        text = ws.receive_text()
    ts = json.loads(text)["ts"]
    assert text == (
        f'{{"stream":"snapshot","ts":"{ts}",'
        '"payload":{"state":"running","desired_state":"running",'
        '"assigned_worker_id":null,"crash_reason":null,"crash_detail":null,'
        '"crash_not_restarted":false,"final_snapshot_refusal":null,'
        '"final_snapshot_failure":null,"final_snapshot_failed_worker_id":null,'
        '"working_set_condition":null,'
        '"backup_retention":null,"creation_incomplete":false,'
        '"working_set_torn_worker_id":null,"has_enabled_backup_schedule":false}}'
    )


def test_no_snapshot_without_the_status_stream() -> None:
    # A log-only subscriber never asked for status, so it gets none: its first
    # frame is the first published log line.
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server, streams="log")) as ws:
        _await_subscribers(bus, str(server), 1)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(stream=EventStream.LOG, payload={"line": "hi"}),
        )
        frame = ws.receive_json()
    assert frame["stream"] == "log"


def test_transition_racing_the_snapshot_read_is_delivered_after_it() -> None:
    """The subscription is registered before the snapshot is read.

    A transition published while the snapshot read is in flight therefore lands
    in the subscription's buffer and is delivered after the snapshot -- never
    lost between the read and the subscribe.
    """

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()

    class _RacingReadServer(_FakeReadServer):
        reads = 0

        async def __call__(self, **kwargs: object) -> object:
            self.reads += 1
            if self.reads == 2:  # the snapshot read (the first is the authz gate)
                bus.publish(
                    server_id=str(server),
                    event=RealTimeEvent(
                        stream=EventStream.STATUS, payload={"state": "stopping"}
                    ),
                )
            return await super().__call__(**kwargs)

    app = _app(bus=bus, read_server=_RacingReadServer(found=True))
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        first = ws.receive_json()
        second = ws.receive_json()
    assert first["stream"] == "snapshot"
    assert second["stream"] == "status"
    assert second["payload"] == {"state": "stopping"}


def test_server_deleted_before_the_snapshot_read_closes_4404() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()

    class _DeletedAfterAuthz(_FakeReadServer):
        reads = 0

        async def __call__(self, **kwargs: object) -> object:
            self.reads += 1
            if self.reads > 1:
                raise ServerNotFoundError("x")
            return await super().__call__(**kwargs)

    app = _app(bus=bus, read_server=_DeletedAfterAuthz(found=True))
    client = _client(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server)) as ws:
            ws.receive_json()
    assert exc.value.code == 4404
    _await_subscribers(bus, str(server), 0)


# --- frame ts carries the worker's emitted_at -----------------------------


def test_frame_ts_uses_worker_emitted_at() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    emitted = dt.datetime(2026, 6, 3, 12, 0, 0, tzinfo=dt.timezone.utc)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(
                stream=EventStream.STATUS,
                payload={"state": "running"},
                emitted_at=emitted,
            ),
        )
        frame = ws.receive_json()
    # The wire frame ``ts`` is the canonical RFC 3339 ``Z`` form (#674), not the
    # ``+00:00`` offset that ``datetime.isoformat()`` would emit for UTC.
    assert frame["ts"] == "2026-06-03T12:00:00Z"


def test_frame_ts_falls_back_to_receive_time_when_unset() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    before = dt.datetime.now(dt.timezone.utc)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(
                stream=EventStream.STATUS, payload={"state": "running"}
            ),
        )
        frame = ws.receive_json()
    after = dt.datetime.now(dt.timezone.utc)
    assert frame["ts"].endswith("Z")
    ts = dt.datetime.fromisoformat(frame["ts"])
    assert before <= ts <= after


# --- frame encoding: exact wire bytes, shared across subscribers (#1701) ---


def test_frame_wire_text_is_the_exact_compact_json() -> None:
    """Pins the wire bytes: key order, compact separators, unescaped non-ASCII.

    The frame used to be serialized by Starlette's ``send_json``
    (``json.dumps(..., separators=(",", ":"), ensure_ascii=False)``); encoding
    once per event must keep the bytes identical for existing clients.
    """

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    emitted = dt.datetime(2026, 6, 3, 12, 0, 0, tzinfo=dt.timezone.utc)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(
                stream=EventStream.LOG,
                payload={"line": "héllo", "stream": "stdout"},
                emitted_at=emitted,
            ),
        )
        text = ws.receive_text()
    assert text == (
        '{"stream":"log","ts":"2026-06-03T12:00:00Z",'
        '"payload":{"line":"héllo","stream":"stdout"}}'
    )


def test_frame_is_encoded_once_for_many_subscribers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One event fanned out to N subscribers builds its frame once (#1701)."""

    from mc_server_dashboard_api.fleet.api import events as events_module

    calls = 0
    real_frame = events_module._frame

    def _counting_frame(event: RealTimeEvent) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return real_frame(event)

    monkeypatch.setattr(events_module, "_frame", _counting_frame)

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with (
        client.websocket_connect(_url(community, server)) as ws1,
        client.websocket_connect(_url(community, server)) as ws2,
        client.websocket_connect(_url(community, server)) as ws3,
    ):
        # All three subscriptions must be registered before the publish; each
        # one's snapshot is sent only after it is.
        for ws in (ws1, ws2, ws3):
            _skip_snapshot(ws)
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(
                stream=EventStream.STATUS, payload={"state": "running"}
            ),
        )
        frames = [ws.receive_json() for ws in (ws1, ws2, ws3)]
    assert all(frame == frames[0] for frame in frames)
    assert calls == 1


def test_gap_marker_frame_is_never_cached() -> None:
    """The adapter reuses one GAP instance across subscriptions and time; a
    cached encoding would freeze its send-time ``ts`` at the first gap forever.
    """

    from mc_server_dashboard_api.fleet.api import events as events_module

    gap = RealTimeEvent(stream=EventStream.GAP)
    calls = 0

    def _build(event: RealTimeEvent) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return events_module._frame(event)

    events_module._encoded(gap, events_module._FRAME_SLOT, _build)
    events_module._encoded(gap, events_module._FRAME_SLOT, _build)
    assert calls == 2


# --- streams parameter: omitted=all, present-but-invalid=rejected ----------


def test_unknown_stream_token_is_rejected_before_accept() -> None:
    bus = InProcessRealTimeEvents()
    app = _app(bus=bus)
    client = _client(app)
    community, server = uuid.uuid4(), uuid.uuid4()
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server, streams="bogus")):
            pass
    assert exc.value.code == 4400
    # Rejected before accept, so no subscription was ever created.
    assert bus.subscriber_count(str(server)) == 0


def test_omitted_streams_subscribes_to_all() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    url = f"/api/communities/{community}/servers/{server}/events"
    cases: list[tuple[EventStream, dict[str, object]]] = [
        (EventStream.STATUS, {"state": "running"}),
        (EventStream.LOG, {"line": "hi"}),
        (EventStream.METRICS, {"cpu_millis": 1}),
        (EventStream.NOTIFICATION, {"kind": "k", "title": "t", "detail": ""}),
    ]
    with client.websocket_connect(url) as ws:
        _skip_snapshot(ws)
        for stream, payload in cases:
            publish_on_app_loop(
                client,
                bus,
                server_id=str(server),
                event=RealTimeEvent(stream=stream, payload=payload),
            )
        delivered = {ws.receive_json()["stream"] for _ in range(4)}
    assert delivered == {"status", "log", "metrics", "notification"}


# --- mid-stream revocation -------------------------------------------------


class _FlippableChecker(PermissionChecker):
    """Allows until ``revoke()`` is called, then denies (mid-stream revocation)."""

    def __init__(self) -> None:
        self._allow = True

    def revoke(self) -> None:
        self._allow = False

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return self._allow


def test_mid_stream_revocation_closes_with_policy_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Shrink the idle re-check window so the test does not wait a real minute.
    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    checker = _FlippableChecker()
    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user()
    app.dependency_overrides[get_current_user_ws] = lambda: make_authentication(user)
    app.dependency_overrides[get_ws_reauthentication] = lambda: _Account(user)
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=True
    )
    app.dependency_overrides[get_permission_checker] = lambda: checker
    app.dependency_overrides[get_read_server] = lambda: _FakeReadServer(found=True)
    app.dependency_overrides[get_real_time_events] = lambda: bus
    client = _client(app)

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server)) as ws:
            _skip_snapshot(ws)
            # A frame published before the flip is still delivered.
            publish_on_app_loop(
                client,
                bus,
                server_id=str(server),
                event=RealTimeEvent(
                    stream=EventStream.STATUS, payload={"state": "running"}
                ),
            )
            frame = ws.receive_json()
            assert frame["payload"] == {"state": "running"}
            # Revoke; the next idle re-check must close the socket.
            checker.revoke()
            ws.receive_json()
    assert exc.value.code == 4403


def test_mid_stream_revocation_closes_despite_busy_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked member on a busy stream is disconnected within the re-authz interval.

    Pre-fix: the fresh timeout resets on every delivered frame, so reauthorize()
    never runs and the revoked member keeps receiving indefinitely.
    Post-fix: the wall-clock deadline elapses regardless of frame traffic and the
    gate re-runs, closing the socket with 4403.
    """

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.5)

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    checker = _FlippableChecker()
    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user()
    app.dependency_overrides[get_current_user_ws] = lambda: make_authentication(user)
    app.dependency_overrides[get_ws_reauthentication] = lambda: _Account(user)
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=True
    )
    app.dependency_overrides[get_permission_checker] = lambda: checker
    app.dependency_overrides[get_read_server] = lambda: _FakeReadServer(found=True)
    app.dependency_overrides[get_real_time_events] = lambda: bus
    client = _client(app)

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server)) as ws:
            _skip_snapshot(ws)
            # Revoke immediately — the stream will stay busy the whole time.
            checker.revoke()
            # Pump frames faster than the re-authz interval so the old code's
            # timeout would reset on every iteration. The client reads each frame
            # so the server loop progresses without send-buffer back-pressure.
            for i in range(30):
                publish_on_app_loop(
                    client,
                    bus,
                    server_id=str(server),
                    event=RealTimeEvent(
                        stream=EventStream.STATUS, payload={"state": str(i)}
                    ),
                )
                time.sleep(0.05)
                ws.receive_json()
            # If we get here the socket was never closed — fail explicitly.
            pytest.fail("socket was not closed despite revocation")
    assert exc.value.code == 4403


def test_deactivated_user_is_closed_4401_at_the_next_reauthorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deactivated account loses its open socket like its next REST call (#3227)."""

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    account = _Account(make_user())
    app.dependency_overrides[get_ws_reauthentication] = lambda: account  # type: ignore[attr-defined]
    client = _client(app)

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server)) as ws:
            _skip_snapshot(ws)
            # Several re-authorizations pass while the account is active.
            time.sleep(0.2)
            publish_on_app_loop(
                client,
                bus,
                server_id=str(server),
                event=RealTimeEvent(
                    stream=EventStream.STATUS, payload={"state": "running"}
                ),
            )
            assert ws.receive_json()["payload"] == {"state": "running"}
            account.deactivate()
            ws.receive_json()
    assert exc.value.code == 4401


def test_reauthorization_gates_on_the_users_current_admin_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate re-runs for the user as re-read, not as the handshake saw it."""

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    class _AdminOnlyChecker(PermissionChecker):
        async def can(
            self, *, user: AuthUser, operation: Permission, resource: ResourceRef
        ) -> bool:
            return user.is_platform_admin

    admin = make_user(is_platform_admin=True)
    account = _Account(admin)
    app = _app()
    app.dependency_overrides[get_current_user_ws] = lambda: make_authentication(admin)  # type: ignore[attr-defined]
    app.dependency_overrides[get_ws_reauthentication] = lambda: account  # type: ignore[attr-defined]
    app.dependency_overrides[get_permission_checker] = _AdminOnlyChecker  # type: ignore[attr-defined]
    client = _client(app)

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(uuid.uuid4(), uuid.uuid4())) as ws:
            _skip_snapshot(ws)
            account.user = dataclasses.replace(admin, is_platform_admin=False)
            ws.receive_json()
    assert exc.value.code == 4403


# --- session lifetime tied to the access token (#1862) ---------------------


def test_socket_closes_4419_when_the_access_token_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The socket ends when the token it was opened with would stop verifying.

    Re-authz keeps passing every 50 ms, so the close can only come from the
    token's own expiry, not from the membership/permission re-check.
    """

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus, expires_in=dt.timedelta(seconds=1))
    client = _client(app)

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server)) as ws:
            _skip_snapshot(ws)
            # A frame published while the token is still valid is delivered.
            publish_on_app_loop(
                client,
                bus,
                server_id=str(server),
                event=RealTimeEvent(
                    stream=EventStream.STATUS, payload={"state": "running"}
                ),
            )
            assert ws.receive_json()["payload"] == {"state": "running"}
            ws.receive_json()
    assert exc.value.code == 4419


def test_token_expiry_during_the_snapshot_read_closes_without_the_snapshot() -> None:
    """A read still in flight at expiry is abandoned; its frame is never sent."""

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()

    class _SlowSnapshotRead(_FakeReadServer):
        reads = 0

        async def __call__(self, **kwargs: object) -> object:
            self.reads += 1
            if self.reads > 1:  # the first read is the accept-time gate
                await asyncio.sleep(2.0)
            return await super().__call__(**kwargs)

    app = _app(
        bus=bus,
        read_server=_SlowSnapshotRead(found=True),
        expires_in=dt.timedelta(seconds=0.3),
    )
    client = _client(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server)) as ws:
            ws.receive_json()
    assert exc.value.code == 4419


def test_token_expiry_closes_despite_busy_stream() -> None:
    """A stream that never goes quiet cannot postpone the expiry close."""

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus, expires_in=dt.timedelta(seconds=0.5))
    client = _client(app)

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(_url(community, server)) as ws:
            _skip_snapshot(ws)
            for i in range(30):
                publish_on_app_loop(
                    client,
                    bus,
                    server_id=str(server),
                    event=RealTimeEvent(
                        stream=EventStream.STATUS, payload={"state": str(i)}
                    ),
                )
                time.sleep(0.05)
                ws.receive_json()
            pytest.fail("socket outlived its access token")
    assert exc.value.code == 4419


def test_disconnect_cleans_up_subscription() -> None:
    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server)):
        assert bus.subscriber_count(str(server)) == 1
    # Leaving the context disconnects the client; the subscription is released.
    for _ in range(100):
        if bus.subscriber_count(str(server)) == 0:
            break
        import time

        time.sleep(0.01)
    assert bus.subscriber_count(str(server)) == 0


def test_disconnect_on_quiet_topic_releases_subscription() -> None:
    """A client that vanishes from a topic with NO traffic is still cleaned up.

    The TestClient context exit *cancels* the handler task outright, which would
    run the cleanup regardless of the bug (#1695). So the disconnect is sent
    while the session is still alive: exactly as under uvicorn, the handler can
    only notice it by reading the socket — nothing else ever wakes it on a topic
    that never publishes.
    """

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        assert bus.subscriber_count(str(server)) == 1
        ws.close(1000)
        for _ in range(100):
            if bus.subscriber_count(str(server)) == 0:
                break
            time.sleep(0.01)
        assert bus.subscriber_count(str(server)) == 0


def test_no_reauthz_queries_after_disconnect_on_quiet_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disconnected client's handler stops re-running the authz gate (#1695)."""

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    class _CountingChecker(PermissionChecker):
        def __init__(self) -> None:
            self.calls = 0

        async def can(
            self, *, user: AuthUser, operation: Permission, resource: ResourceRef
        ) -> bool:
            self.calls += 1
            return True

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    checker = _CountingChecker()
    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user()
    app.dependency_overrides[get_current_user_ws] = lambda: make_authentication(user)
    app.dependency_overrides[get_ws_reauthentication] = lambda: _Account(user)
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=True
    )
    app.dependency_overrides[get_permission_checker] = lambda: checker
    app.dependency_overrides[get_read_server] = lambda: _FakeReadServer(found=True)
    app.dependency_overrides[get_real_time_events] = lambda: bus
    client = _client(app)

    with client.websocket_connect(_url(community, server)) as ws:
        ws.close(1000)
        # Once the subscription is released the handler has exited its loop, so
        # the call count observed afterwards can only change if a zombie re-authz
        # survived the disconnect.
        for _ in range(100):
            if bus.subscriber_count(str(server)) == 0:
                break
            time.sleep(0.01)
        assert bus.subscriber_count(str(server)) == 0
        calls_after_release = checker.calls
        time.sleep(0.2)  # several re-authz intervals
        assert checker.calls == calls_after_release


def test_client_sent_data_is_ignored_and_delivery_continues() -> None:
    """The socket is send-only: client frames are read and discarded (#1695)."""

    bus = InProcessRealTimeEvents()
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(bus=bus)
    client = _client(app)
    with client.websocket_connect(_url(community, server)) as ws:
        _skip_snapshot(ws)
        ws.send_text("ping")
        publish_on_app_loop(
            client,
            bus,
            server_id=str(server),
            event=RealTimeEvent(
                stream=EventStream.STATUS, payload={"state": "running"}
            ),
        )
        frame = ws.receive_json()
    assert frame["stream"] == "status"


class _GoneDuringReadSocket:
    """A client that disconnects while the snapshot is being read.

    Once the disconnect has been received, any send or close is what uvicorn
    rejects with ``RuntimeError`` ("Unexpected ASGI message ... after sending
    'websocket.close'"); the relay must notice the client is gone instead.
    """

    def __init__(self) -> None:
        self.gone = asyncio.Event()

    async def receive(self) -> dict[str, object]:
        self.gone.set()
        return {"type": "websocket.disconnect"}

    async def send_text(self, text: str) -> None:
        raise RuntimeError("Unexpected ASGI message 'websocket.send'")

    async def close(self, code: int) -> None:
        raise RuntimeError("Unexpected ASGI message 'websocket.close'")


@pytest.mark.parametrize("snapshot_text", ["{}", None], ids=["send", "close-4404"])
async def test_client_gone_during_the_snapshot_read_ends_the_relay_quietly(
    snapshot_text: str | None,
) -> None:
    from mc_server_dashboard_api.fleet.api import events as events_module

    socket = _GoneDuringReadSocket()
    bus = InProcessRealTimeEvents()
    subscription = bus.subscribe(server_id="s", streams=frozenset({EventStream.STATUS}))

    async def _snapshot() -> str | None:
        await socket.gone.wait()
        await asyncio.sleep(0)  # the reader task observes the disconnect
        return snapshot_text

    async def _reauthorize() -> int | None:
        return None

    async def _encode(event: RealTimeEvent) -> str | None:
        raise AssertionError("no events are published in this test")

    await events_module._relay(
        socket,  # type: ignore[arg-type]
        subscription,
        reauthorize=_reauthorize,
        encode=_encode,
        snapshot=_snapshot,
        expires_at=make_authentication().expires_at,
    )
    await subscription.aclose()


async def test_client_gone_during_work_cancelled_by_expiry_ends_quietly() -> None:
    """Expiry cancels work after the client left: no close is sent (#1862).

    The 4419 close is skipped once the disconnect has been consumed, so the
    expiry's cancellation adds no send-after-disconnect path.
    """

    from mc_server_dashboard_api.fleet.api import events as events_module

    socket = _GoneDuringReadSocket()
    bus = InProcessRealTimeEvents()
    subscription = bus.subscribe(server_id="s", streams=frozenset({EventStream.STATUS}))

    async def _snapshot() -> str | None:
        await asyncio.sleep(10)  # still in flight when the token lapses
        return "{}"

    async def _reauthorize() -> int | None:
        return None

    async def _encode(event: RealTimeEvent) -> str | None:
        raise AssertionError("no events are published in this test")

    await asyncio.wait_for(
        events_module._relay(
            socket,  # type: ignore[arg-type]
            subscription,
            reauthorize=_reauthorize,
            encode=_encode,
            snapshot=_snapshot,
            expires_at=make_authentication(
                expires_in=dt.timedelta(seconds=0.1)
            ).expires_at,
        ),
        timeout=5,
    )
    await subscription.aclose()


class _SlowCloseSocket:
    """A connected client whose close handshake is slow (back-pressured).

    Mirrors Starlette: once a close has been started, any further send or
    close raises ``RuntimeError``. ``started`` / ``completed`` record the close
    codes, so a close cancelled midway shows up as started but not completed.
    """

    def __init__(self) -> None:
        self.started: list[int] = []
        self.completed: list[int] = []
        self._never = asyncio.Event()

    async def receive(self) -> dict[str, object]:
        await self._never.wait()  # the client never leaves
        raise AssertionError("unreachable")

    async def send_text(self, text: str) -> None:
        if self.started:
            raise RuntimeError('Cannot call "send" once a close message has been sent.')

    async def close(self, code: int) -> None:
        if self.started:
            raise RuntimeError('Cannot call "send" once a close message has been sent.')
        self.started.append(code)
        await asyncio.sleep(0.4)  # still in flight when the token lapses
        self.completed.append(code)


async def _relay_with_slow_close(
    *,
    snapshot: Callable[[], Awaitable[str | None]] | None,
    reauthorize: Callable[[], Awaitable[int | None]],
) -> _SlowCloseSocket:
    from mc_server_dashboard_api.fleet.api import events as events_module

    socket = _SlowCloseSocket()
    bus = InProcessRealTimeEvents()
    subscription = bus.subscribe(server_id="s", streams=frozenset({EventStream.STATUS}))

    async def _encode(event: RealTimeEvent) -> str | None:
        raise AssertionError("no events are published in this test")

    await asyncio.wait_for(
        events_module._relay(
            socket,  # type: ignore[arg-type]
            subscription,
            reauthorize=reauthorize,
            encode=_encode,
            snapshot=snapshot,
            expires_at=make_authentication(
                expires_in=dt.timedelta(seconds=0.2)
            ).expires_at,
        ),
        timeout=5,
    )
    await subscription.aclose()
    return socket


async def test_expiry_during_a_pending_4404_close_neither_cancels_nor_repeats_it() -> (
    None
):
    """A 4404 close already under way completes; no 4419 follows it (#1862)."""

    async def _gone() -> str | None:
        return None  # the server was deleted: the relay closes 4404

    async def _reauthorize() -> int | None:
        return None

    socket = await _relay_with_slow_close(snapshot=_gone, reauthorize=_reauthorize)
    assert socket.started == [4404]
    assert socket.completed == [4404]


async def test_expiry_during_a_pending_4403_close_neither_cancels_nor_repeats_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 4403 re-authz close already under way completes; no 4419 follows it."""

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    async def _revoked() -> int | None:
        return 4403

    socket = await _relay_with_slow_close(snapshot=None, reauthorize=_revoked)
    assert socket.started == [4403]
    assert socket.completed == [4403]


async def test_cancellation_while_parked_leaves_no_orphan_tasks() -> None:
    """Server shutdown cancels a parked handler; its helper tasks die with it.

    Drives the delivery loop directly: cancelled while idle (no events, client
    still connected), it must tear down its companion reader and pending-event
    tasks before the cancellation propagates — an orphaned reader would outlive
    every connection parked at shutdown.
    """

    from mc_server_dashboard_api.fleet.api import events as events_module

    class _ParkedSocket:
        async def receive(self) -> dict[str, object]:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    bus = InProcessRealTimeEvents()
    subscription = bus.subscribe(server_id="s", streams=frozenset({EventStream.STATUS}))

    async def _reauthorize() -> int | None:
        return None

    async def _encode(event: RealTimeEvent) -> str | None:
        raise AssertionError("no events are published in this test")

    task = asyncio.create_task(
        events_module._relay(
            _ParkedSocket(),  # type: ignore[arg-type]
            subscription,
            reauthorize=_reauthorize,
            encode=_encode,
            snapshot=None,
            expires_at=make_authentication().expires_at,
        )
    )
    await asyncio.sleep(0.01)  # let the loop park on its helper tasks
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await subscription.aclose()
    # The helpers are cancelled without being awaited (the teardown must not
    # suspend); give the loop a few ticks to collect them, then require that
    # nothing survived.
    current = asyncio.current_task()
    for _ in range(10):
        leftovers = {t for t in asyncio.all_tasks() if t is not current}
        if not leftovers:
            break
        await asyncio.wait(leftovers, timeout=1)
    assert {t for t in asyncio.all_tasks() if t is not current} == set()


# --- transient database failures (#3313) -----------------------------------


def _assert_one_line(caplog: pytest.LogCaptureFixture) -> None:
    """The failure was logged once, as a WARNING without a traceback."""

    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(records) == 1, [r.getMessage() for r in records]
    assert records[0].levelno == logging.WARNING
    assert records[0].exc_info is None


def test_handshake_authentication_database_failure_refuses_1013(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The real handshake authentication, against an unreachable database.

    The token verifies, so the user load is what fails: the handshake is
    refused with 1013 and logged as one line, not an unhandled ASGI error.
    """

    app = _shared_app
    app.dependency_overrides.clear()  # the real get_current_user_ws
    client = _client(app)
    monkeypatch.setattr(
        app.state, "engine", create_engine("postgresql+asyncpg://u:p@127.0.0.1:5/x")
    )
    token = _build_token_service(
        app.state.settings.auth.token, SystemClock()
    ).issue_access_token(make_user().id)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                _url(uuid.uuid4(), uuid.uuid4()),
                headers={"Authorization": f"Bearer {token}"},
            ):
                pass
    assert exc.value.code == 1013
    _assert_one_line(caplog)


class _UnreachableVisibility(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        raise ConnectionRefusedError(111, "Connect call failed")


def test_handshake_authorization_database_failure_refuses_1013(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app()
    app.dependency_overrides[get_membership_visibility] = _UnreachableVisibility  # type: ignore[attr-defined]
    with caplog.at_level(logging.WARNING):
        _assert_rejected(app, 1013)
    _assert_one_line(caplog)


class _FullDatabaseVisibility(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        raise server_error(
            asyncpg.TooManyConnectionsError("sorry, too many clients already")
        )


def test_handshake_against_a_full_database_refuses_1013(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A full server refuses the connect: an outage too, not a bug (#3995)."""

    app = _app()
    app.dependency_overrides[get_membership_visibility] = _FullDatabaseVisibility  # type: ignore[attr-defined]
    with caplog.at_level(logging.WARNING):
        _assert_rejected(app, 1013)
    _assert_one_line(caplog)


class _ConnectedSocket:
    """A client that stays connected and records the close codes it is sent."""

    def __init__(self) -> None:
        self.closed: list[int] = []

    async def receive(self) -> dict[str, object]:
        await asyncio.Event().wait()  # the client never leaves
        raise AssertionError("unreachable")

    async def send_text(self, text: str) -> None:
        pass

    async def close(self, code: int) -> None:
        self.closed.append(code)


async def _relay_reauthorizing(
    reauthorize: Callable[[], Awaitable[int | None]],
) -> _ConnectedSocket:
    from mc_server_dashboard_api.fleet.api import events as events_module

    socket = _ConnectedSocket()
    bus = InProcessRealTimeEvents()
    subscription = bus.subscribe(server_id="s", streams=frozenset({EventStream.STATUS}))

    async def _encode(event: RealTimeEvent) -> str | None:
        raise AssertionError("no events are published in this test")

    try:
        await asyncio.wait_for(
            events_module._relay(
                socket,  # type: ignore[arg-type]
                subscription,
                reauthorize=reauthorize,
                encode=_encode,
                snapshot=None,
                expires_at=make_authentication().expires_at,
            ),
            timeout=5,
        )
    finally:
        await subscription.aclose()
    return socket


async def test_a_hung_reauthorization_closes_1013_at_its_bound(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A frozen database cannot park the relay in the re-check."""

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(dependencies_module, "WS_DATABASE_TIMEOUT_SECONDS", 0.1)

    async def _hung() -> int | None:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    with caplog.at_level(logging.WARNING):
        socket = await _relay_reauthorizing(_hung)
    assert socket.closed == [1013]
    _assert_one_line(caplog)


async def test_a_reauthorization_database_failure_closes_1013(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    async def _unreachable() -> int | None:
        raise ConnectionRefusedError(111, "Connect call failed")

    with caplog.at_level(logging.WARNING):
        socket = await _relay_reauthorizing(_unreachable)
    assert socket.closed == [1013]
    _assert_one_line(caplog)


async def test_a_reauthorization_bug_is_not_masked_as_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)

    async def _bug() -> int | None:
        raise ValueError("bug")

    with pytest.raises(ValueError, match="bug"):
        await _relay_reauthorizing(_bug)


# --- bounded handshake, snapshot and stuck reads (#3426) -------------------


async def _no_answer(*_args: object, **_kwargs: object) -> NoReturn:
    """A read waiting on a frozen database: no answer within the bound under test."""

    await asyncio.sleep(5)
    raise AssertionError("the read was not bounded")


async def _refused(*_args: object, **_kwargs: object) -> NoReturn:
    raise ConnectionRefusedError(111, "Connect call failed")


async def _snapshot_bug(*_args: object, **_kwargs: object) -> NoReturn:
    raise ValueError("bug")


def test_handshake_authentication_with_no_answer_refuses_1013(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A frozen database cannot park the handshake past the client giving up.

    Unbounded, the handshake would be accepted once the database thawed, long
    after the browser abandoned it.
    """

    monkeypatch.setattr(dependencies_module, "WS_HANDSHAKE_DEADLINE_SECONDS", 0.1)
    monkeypatch.setattr(dependencies_module, "_authenticate_ws", _no_answer)
    app = _shared_app
    app.dependency_overrides.clear()  # the real get_current_user_ws
    client = _client(app)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(_url(uuid.uuid4(), uuid.uuid4())):
                pass
    assert exc.value.code == 1013
    _assert_one_line(caplog)


class _NoAnswerVisibility(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return await _no_answer()


def test_handshake_authorization_with_no_answer_refuses_1013(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(dependencies_module, "WS_HANDSHAKE_DEADLINE_SECONDS", 0.1)
    app = _app()
    app.dependency_overrides[get_membership_visibility] = _NoAnswerVisibility  # type: ignore[attr-defined]
    with caplog.at_level(logging.WARNING):
        _assert_rejected(app, 1013)
    _assert_one_line(caplog)


# --- one deadline for the whole handshake (#3440) ---------------------------


class _SlowVisibility(MembershipVisibility):
    """A member, answered ``seconds`` late."""

    def __init__(self, seconds: float) -> None:
        self._seconds = seconds

    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        await asyncio.sleep(self._seconds)
        return True


def test_handshake_phases_together_past_the_deadline_are_refused_before_accept(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The authentication and the gate share one budget, not one bound each.

    Each phase answers well within the bound on one read, but the two
    together outlast the handshake's deadline: the server would already have
    dropped the connection, so it must not be accepted.
    """

    monkeypatch.setattr(dependencies_module, "WS_HANDSHAKE_DEADLINE_SECONDS", 0.3)
    user = make_user()

    async def _slow_authentication(_websocket: object) -> Authentication:
        await asyncio.sleep(0.2)
        return make_authentication(user)

    monkeypatch.setattr(dependencies_module, "_authenticate_ws", _slow_authentication)
    app = _app()
    del app.dependency_overrides[get_current_user_ws]  # type: ignore[attr-defined]
    app.dependency_overrides[get_membership_visibility] = lambda: _SlowVisibility(0.2)  # type: ignore[attr-defined]

    with caplog.at_level(logging.WARNING):
        _assert_rejected(app, 1013)
    _assert_one_line(caplog)


class _FakeClock:
    """A monotonic clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _ClockedVisibility(MembershipVisibility):
    """A member, answered once ``clock`` has moved ``seconds`` on."""

    def __init__(self, clock: _FakeClock, seconds: float) -> None:
        self._clock = clock
        self._seconds = seconds

    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        self._clock.now += self._seconds
        return True


class _ClockedChecker(PermissionChecker):
    """Allows, once ``clock`` has moved ``seconds`` on."""

    def __init__(self, clock: _FakeClock, seconds: float) -> None:
        self._clock = clock
        self._seconds = seconds

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        self._clock.now += self._seconds
        return True


def _app_on_clock(
    clock: _FakeClock, *, membership_seconds: float, permission_seconds: float
) -> object:
    app = _app()
    app.dependency_overrides[get_ws_handshake_deadline] = lambda: WsHandshakeDeadline(  # type: ignore[attr-defined]
        clock() + dependencies_module.WS_HANDSHAKE_DEADLINE_SECONDS, clock
    )
    app.dependency_overrides[get_membership_visibility] = lambda: _ClockedVisibility(  # type: ignore[attr-defined]
        clock, membership_seconds
    )
    app.dependency_overrides[get_permission_checker] = lambda: _ClockedChecker(  # type: ignore[attr-defined]
        clock, permission_seconds
    )
    return app


def test_a_phase_answering_at_the_deadline_is_refused_before_accept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Accept re-checks the deadline: a gate that answered too late is refused."""

    deadline = dependencies_module.WS_HANDSHAKE_DEADLINE_SECONDS
    app = _app_on_clock(
        _FakeClock(), membership_seconds=deadline - 1.0, permission_seconds=1.0
    )

    with caplog.at_level(logging.WARNING):
        _assert_rejected(app, 1013)
    _assert_one_line(caplog)


def test_a_handshake_within_the_deadline_is_accepted() -> None:
    deadline = dependencies_module.WS_HANDSHAKE_DEADLINE_SECONDS
    app = _app_on_clock(
        _FakeClock(), membership_seconds=deadline - 1.0, permission_seconds=0.9
    )
    client = _client(app)

    with client.websocket_connect(_url(uuid.uuid4(), uuid.uuid4())) as ws:
        _skip_snapshot(ws)


class _SnapshotFails(_FakeReadServer):
    """Answers the handshake's ownership check, then fails the snapshot read."""

    def __init__(self, failure: Callable[[], Awaitable[object]]) -> None:
        super().__init__(found=True)
        self._failure = failure
        self._reads = 0

    async def __call__(self, **kwargs: object) -> object:
        self._reads += 1
        if self._reads == 1:
            return await super().__call__(**kwargs)
        return await self._failure()


@pytest.mark.parametrize(
    "failure", [_no_answer, _refused], ids=["no-answer", "transient-error"]
)
def test_snapshot_database_failure_closes_1013(
    failure: Callable[[], Awaitable[object]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(dependencies_module, "WS_DATABASE_TIMEOUT_SECONDS", 0.1)
    client = _client(_app(read_server=_SnapshotFails(failure)))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(_url(uuid.uuid4(), uuid.uuid4())) as ws:
                ws.receive_json()
    assert exc.value.code == 1013
    _assert_one_line(caplog)


def test_a_snapshot_bug_is_not_masked_as_transient() -> None:
    client = _client(_app(read_server=_SnapshotFails(_snapshot_bug)))

    with pytest.raises(ValueError, match="bug"):
        with client.websocket_connect(_url(uuid.uuid4(), uuid.uuid4())) as ws:
            ws.receive_json()


async def test_a_read_stuck_past_its_cancellation_still_closes_1013_at_its_bound(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The bound does not wait for a cancelled read to finish.

    Against a frozen database, cancelling a query does not end it: the
    driver's cleanup (a cancel request, a rollback) waits on the same
    database. Awaiting it would wait as long as the freeze does.
    """

    from mc_server_dashboard_api.fleet.api import events as events_module

    monkeypatch.setattr(events_module, "_REAUTHZ_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(dependencies_module, "WS_DATABASE_TIMEOUT_SECONDS", 0.1)
    thawed = asyncio.Event()

    async def _stuck() -> int | None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await thawed.wait()  # the cleanup waits on the database too
            raise
        raise AssertionError("unreachable")

    try:
        with caplog.at_level(logging.WARNING):
            socket = await _relay_reauthorizing(_stuck)
    finally:
        thawed.set()
    assert socket.closed == [1013]
    _assert_one_line(caplog)
