"""Endpoint tests for the servers router (Section 6.5).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies:

- the two-layer gate per route: non-member -> 404, member-without-permission ->
  403, authorized member -> 2xx;
- domain-error -> HTTP-code mapping (unknown type/backend 422, backend-immutable
  409, update/delete-while-running 409, cross-community / missing server 404);
- per-resource gating with the *real* role+grant checker: a grant on server X
  opens exactly X (server Y stays 403), and a server in community A is invisible
  through community B's routes (cross-community isolation).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import pathlib
import uuid
from types import SimpleNamespace

import pytest
import sqlalchemy.exc
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.community.adapters.permission_checker import (
    RepositoryMembershipVisibility,
    RoleGrantPermissionChecker,
)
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
from mc_server_dashboard_api.config import DatabaseSettings, Settings
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_bedrock_joinability,
    get_create_server,
    get_current_user,
    get_delete_server,
    get_enabled_backup_schedules,
    get_list_servers,
    get_membership_visibility,
    get_permission_checker,
    get_read_server,
    get_update_server,
)
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.name_characters import MAX_NAME_LENGTH
from mc_server_dashboard_api.servers.api.servers import (
    JoinHostnameConfig,
    get_join_hostname_config,
)
from mc_server_dashboard_api.servers.application.manage_server import (
    BedrockJoinability,
    CreateServer,
    DeleteServer,
    EnabledBackupSchedules,
    ReadServer,
    UpdateServer,
)
from mc_server_dashboard_api.servers.domain.config_bounds import (
    MAX_CONFIG_BYTES,
    MAX_CONFIG_DEPTH,
)
from mc_server_dashboard_api.servers.domain.cpu_allocation import (
    CPU_ALLOCATION_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupStorageUnavailableError,
    CommunityNotFoundError,
    FileTooLargeError,
    InvalidCpuAllocationError,
    InvalidMemoryLimitError,
    InvalidSnapshotIntervalError,
    PermissionDeniedError,
    PlatformManagedKeyError,
    PortAlreadyTakenError,
    PortOutOfRangeError,
    PortRangeExhaustedError,
    RetiredConfigKeyError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileStorageUnavailableError,
    ServerNotFoundError,
    ServerNotStoppedError,
    ServerPartlyDeletedError,
    ServerPropertiesMissingError,
    UnknownServerTypeError,
    UnsupportedEditionError,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
)
from mc_server_dashboard_api.servers.domain.memory_limit import (
    MEMORY_LIMIT_CEILING_MB,
    MEMORY_LIMIT_CONFIG_KEY,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.ports import (
    PortRange,
    pick_lowest_free_port,
)
from mc_server_dashboard_api.servers.domain.schedule import (
    Cadence,
    Schedule,
    ScheduleAction,
    ScheduleId,
)
from mc_server_dashboard_api.servers.domain.server_properties import RCON_PORT
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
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
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError,
    UnsupportedServerTypeError,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    UnknownVersionError as CatalogUnknownVersionError,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.community.fakes import FakeAuthzUnitOfWork
from tests.core.fakes import RecordingSleep
from tests.identity.fakes import make_user
from tests.servers.fakes import (
    ClearCreationFailsRepository,
    FakeBackupArchiveStore,
    FakeClock,
    FakeFileStore,
    FakeLifecycleLock,
    FakePluginRepository,
    FakeScheduleRepository,
    FakeUnitOfWork,
    FakeVersionValidator,
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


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


def _server_entity(
    *,
    community_id: uuid.UUID,
    server_id: uuid.UUID | None = None,
    name: str = "survival",
    desired: DesiredState = DesiredState.STOPPED,
    observed: ObservedState = ObservedState.STOPPED,
    slug: str = "amber-falcon-42",
) -> Server:
    return Server(
        id=ServerId(server_id or uuid.uuid4()),
        community_id=ServersCommunityId(community_id),
        name=ServerName(name),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={"motd": "hi"},
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
        slug=slug,
    )


def _geyser_plugin(
    server_id: ServerId, *, enabled: bool = True, rel_path: str = "plugins/Geyser.jar"
) -> ServerPlugin:
    # A minimal plugin row detected as Geyser by is_geyser_plugin() via
    # mod_identifier (issue #1555 tests need real plugin rows, not a stubbed
    # bool, so the response gate exercises the actual has_enabled_geyser()
    # predicate end to end).
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=rel_path,
        filename=rel_path.rsplit("/", 1)[-1],
        display_name="Geyser-Spigot",
        description=None,
        loader_type=LoaderType.PLUGIN,
        source=PluginSource.LOCAL,
        source_project_id=None,
        source_version_id=None,
        version_number=None,
        checksum_sha512="abc",
        sha256=None,
        size_bytes=100,
        enabled=enabled,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        mod_identifier="Geyser-Spigot",
    )


def _bedrock_joinability(*plugins: ServerPlugin) -> BedrockJoinability:
    """A real :class:`BedrockJoinability` backed by in-memory plugin rows.

    Exercises the actual has_enabled_geyser() predicate (issue #1555) rather
    than a stubbed boolean, so these HTTP-level tests catch a drift in the
    predicate itself, not just in the response-gating wiring.
    """

    repo = FakePluginRepository()
    for plugin in plugins:
        repo.seed(plugin)
    return BedrockJoinability(uow=FakeUnitOfWork(plugins=repo))


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _app(
    *,
    member: bool,
    allow: bool,
    create: _FakeUseCase | CreateServer | None = None,
    read: _FakeUseCase | None = None,
    list_: _FakeUseCase | None = None,
    update: _FakeUseCase | UpdateServer | None = None,
    delete: _FakeUseCase | DeleteServer | None = None,
    join_config: JoinHostnameConfig | None = None,
    bedrock: BedrockJoinability | None = None,
    backup_schedules: EnabledBackupSchedules | None = None,
    recorder: RecordingAuditRecorder | None = None,
) -> object:
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    if create is not None:
        app.dependency_overrides[get_create_server] = lambda: create
    if read is not None:
        app.dependency_overrides[get_read_server] = lambda: read
    if list_ is not None:
        app.dependency_overrides[get_list_servers] = lambda: list_
    if update is not None:
        app.dependency_overrides[get_update_server] = lambda: update
    if delete is not None:
        app.dependency_overrides[get_delete_server] = lambda: delete
    if join_config is not None:
        app.dependency_overrides[get_join_hostname_config] = lambda: join_config
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    if backup_schedules is not None:
        app.dependency_overrides[get_enabled_backup_schedules] = lambda: (
            backup_schedules
        )
    # Always overridden (never a live DB in this fake-only suite): no plugins by
    # default, i.e. no server is Geyser-enabled unless a test seeds one.
    app.dependency_overrides[get_bedrock_joinability] = lambda: (
        bedrock if bedrock is not None else _bedrock_joinability()
    )
    return app


def _create_body() -> dict[str, object]:
    return {
        "name": "survival",
        "mc_edition": "java",
        "mc_version": "1.21.1",
        "server_type": "vanilla",
        "config": {"motd": "hi"},
    }


# --- two-layer gate --------------------------------------------------------


def test_non_member_gets_404_on_create() -> None:
    app = _app(member=False, allow=True, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_create() -> None:
    app = _app(member=True, allow=False, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 403


def test_authorized_member_creates_server() -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    use_case = _FakeUseCase(result=server)
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(f"/api/communities/{community}/servers", json=_create_body())
    assert resp.status_code == 201
    assert resp.json()["desired_state"] == "stopped"


def test_create_forwards_and_reads_back_memory_limit() -> None:
    # The memory limit (#705) is carried on config; the response surfaces it both
    # in the raw config blob and as the typed memory_limit_mb field.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.config = {**server.config, MEMORY_LIMIT_CONFIG_KEY: 2048}
    use_case = _FakeUseCase(result=server)
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community}/servers",
        json={
            **_create_body(),
            "config": {"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 2048},
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["memory_limit_mb"] == 2048
    assert body["config"][MEMORY_LIMIT_CONFIG_KEY] == 2048
    assert use_case.calls[0]["config"] == {"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 2048}


def test_create_top_level_memory_limit_merges_into_config() -> None:
    # A top-level ``memory_limit_mb`` on the request body is merged into the
    # config dict so the value round-trips through create (#1849). Clients see
    # the field at the top level of the response and naturally send it the same
    # way — the endpoint must accept both locations.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.config = {**server.config, MEMORY_LIMIT_CONFIG_KEY: 2048}
    use_case = _FakeUseCase(result=server)
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community}/servers",
        json={**_create_body(), "memory_limit_mb": 2048},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["memory_limit_mb"] == 2048
    # The use case must receive the value inside config, not as a separate kwarg.
    assert use_case.calls[0]["config"] == {"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 2048}


def test_create_memory_limit_conflict_is_422() -> None:
    # When both the top-level field and the config key are present with
    # different values, the endpoint rejects the ambiguity (issue #2148).
    app = _app(member=True, allow=True, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers",
        json={
            **_create_body(),
            "memory_limit_mb": 2048,
            "config": {"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 4096},
        },
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "memory_limit_conflict"


def test_create_memory_limit_same_in_both_locations_is_accepted() -> None:
    # When both the top-level field and the config key are present with the
    # same value, the request is accepted (no ambiguity) — issue #2148.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.config = {**server.config, MEMORY_LIMIT_CONFIG_KEY: 2048}
    use_case = _FakeUseCase(result=server)
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community}/servers",
        json={
            **_create_body(),
            "memory_limit_mb": 2048,
            "config": {"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 2048},
        },
    )
    assert resp.status_code == 201
    assert use_case.calls[0]["config"] == {"motd": "hi", MEMORY_LIMIT_CONFIG_KEY: 2048}


def test_create_without_memory_limit_reads_back_none() -> None:
    # Default-unset: no key, memory_limit_mb is null (#705).
    community = uuid.uuid4()
    use_case = _FakeUseCase(result=_server_entity(community_id=community))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(f"/api/communities/{community}/servers", json=_create_body())
    assert resp.status_code == 201
    assert resp.json()["memory_limit_mb"] is None


def test_create_invalid_memory_limit_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=InvalidMemoryLimitError("1")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_memory_limit"


def test_create_forwards_and_reads_back_cpu_allocation() -> None:
    # The CPU allocation (#722) is carried on config; the response surfaces it both
    # in the raw config blob and as the typed cpu_millis field.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.config = {**server.config, CPU_ALLOCATION_CONFIG_KEY: 2000}
    use_case = _FakeUseCase(result=server)
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community}/servers",
        json={
            **_create_body(),
            "config": {"motd": "hi", CPU_ALLOCATION_CONFIG_KEY: 2000},
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["cpu_millis"] == 2000
    assert body["config"][CPU_ALLOCATION_CONFIG_KEY] == 2000
    assert use_case.calls[0]["config"] == {
        "motd": "hi",
        CPU_ALLOCATION_CONFIG_KEY: 2000,
    }


def test_create_without_cpu_allocation_reads_back_none() -> None:
    # Default-unset: no key, cpu_millis is null (#722).
    community = uuid.uuid4()
    use_case = _FakeUseCase(result=_server_entity(community_id=community))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(f"/api/communities/{community}/servers", json=_create_body())
    assert resp.status_code == 201
    assert resp.json()["cpu_millis"] is None


def test_create_invalid_cpu_allocation_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=InvalidCpuAllocationError("1")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_cpu_allocation"


def test_create_defaults_accept_eula_to_false() -> None:
    # Omitting accept_eula forwards False to the use case (no eula.txt seeded),
    # keeping today's repairable first-start crash flow (issue #198).
    community = uuid.uuid4()
    use_case = _FakeUseCase(result=_server_entity(community_id=community))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(f"/api/communities/{community}/servers", json=_create_body())
    assert resp.status_code == 201
    assert use_case.calls[0]["accept_eula"] is False


def test_create_forwards_accept_eula_true() -> None:
    # accept_eula=true reaches the use case, which seeds eula.txt (issue #198).
    community = uuid.uuid4()
    use_case = _FakeUseCase(result=_server_entity(community_id=community))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community}/servers",
        json={**_create_body(), "accept_eula": True},
    )
    assert resp.status_code == 201
    assert use_case.calls[0]["accept_eula"] is True


def test_non_member_gets_404_on_read() -> None:
    app = _app(member=False, allow=True, read=_FakeUseCase())
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_delete() -> None:
    app = _app(member=True, allow=False, delete=_FakeUseCase())
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}")
    assert resp.status_code == 403


# --- domain-error mapping --------------------------------------------------


def test_create_unknown_server_type_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=UnknownServerTypeError("x")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_server_type"


def test_create_unsupported_type_forge_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=UnsupportedServerTypeError("forge")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "unsupported_server_type"


def test_create_unknown_version_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=CatalogUnknownVersionError("vanilla 9.9.9")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "unknown_version"


def test_create_unsupported_edition_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=UnsupportedEditionError("bedrock")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "unsupported_edition"


def test_create_catalog_unavailable_is_503() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=CatalogUnavailableError("source down")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 503
    assert resp.json()["reason"] == "catalog_unavailable"


def test_create_defaults_game_port_to_none() -> None:
    # Omitting game_port forwards None so the use case auto-assigns (issue #243).
    community = uuid.uuid4()
    use_case = _FakeUseCase(result=_server_entity(community_id=community))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(f"/api/communities/{community}/servers", json=_create_body())
    assert resp.status_code == 201
    assert use_case.calls[0]["game_port"] is None


def test_create_forwards_explicit_game_port() -> None:
    community = uuid.uuid4()
    use_case = _FakeUseCase(result=_server_entity(community_id=community))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{community}/servers",
        json={**_create_body(), "game_port": 25570},
    )
    assert resp.status_code == 201
    assert use_case.calls[0]["game_port"] == 25570


def test_create_port_out_of_range_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=PortOutOfRangeError("80")),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers",
        json={**_create_body(), "game_port": 25570},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "port_out_of_range"


def test_create_port_taken_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=PortAlreadyTakenError("25565")),
    )
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers",
        json={**_create_body(), "game_port": 25565},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "port_taken"


def test_create_port_range_exhausted_is_503() -> None:
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(error=PortRangeExhaustedError("25565-25664")),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 503
    assert resp.json()["reason"] == "port_range_exhausted"


def _wired_game_port_range() -> PortRange:
    # The game-port range the composition root gives create and update, from the
    # shipped defaults (25565..25664, relay off).
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                engine=create_async_engine("postgresql+asyncpg://u:p@localhost/db"),
                settings=Settings(database=DatabaseSettings(url="postgresql://x/y")),
                real_time_events=InProcessRealTimeEvents(),
            )
        )
    )
    create = get_create_server(
        request,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        FakeFileStore(),
    )
    return create.port_range


def test_auto_assign_skips_the_rcon_port() -> None:
    # Every server's in-container RCON port is 25575 (issue #4543): with the
    # ports below it held, the next server gets the one above it.
    taken = set(range(25565, RCON_PORT))
    assert pick_lowest_free_port(_wired_game_port_range(), taken=taken) == 25576


def test_create_with_the_rcon_port_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=FakeUnitOfWork(),
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=_wired_game_port_range(),
        ),
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers",
        json={**_create_body(), "game_port": RCON_PORT},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "port_taken"


def test_update_to_the_rcon_port_is_409_and_changes_nothing() -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.game_port = 25566
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    file_store = FakeFileStore()
    file_store.files["server.properties"] = b"server-port=25566\n"
    app = _app(
        member=True,
        allow=True,
        update=UpdateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            file_store=file_store,
            port_range=_wired_game_port_range(),
        ),
    )
    resp = _client(app).patch(
        f"/api/communities/{community}/servers/{server.id.value}",
        json={"game_port": RCON_PORT},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "port_taken"
    assert uow.servers.by_id[server.id].game_port == 25566
    assert uow.commits == 0
    assert file_store.writes == []


def test_create_in_a_concurrently_deleted_community_is_404() -> None:
    # issue #2940: the community is deleted between the authorization gate's
    # membership read and the commit that emits the server INSERT, so the row's FK
    # to community is violated there. The route answers with the same 404 the gate
    # itself raises a moment earlier for a community that is gone.
    app = _app(
        member=True,
        allow=True,
        create=_FakeUseCase(
            error=CommunityNotFoundError("fk_server_community_id_community")
        ),
    )
    client = _client(app)
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())
    assert resp.status_code == 404
    assert resp.json()["reason"] == "not_found"


def test_create_seed_failed_is_503_and_audits_the_committed_row() -> None:
    # Seeding runs after the row commits (issue #243), so the server exists despite
    # the 503. That change stands, so it is audited as a success (issue #3483).
    community = uuid.uuid4()
    uow = FakeUnitOfWork()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(fail_write=True),
            port_range=PortRange(start=25565, end=25664),
        ),
        recorder=recorder,
    )
    resp = _client(app).post(
        f"/api/communities/{community}/servers", json=_create_body()
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "seed_failed"
    assert uow.commits == 1
    [server_id] = uow.servers.by_id
    # It names the server, which the caller can open and delete (issue #4068).
    assert resp.json()["server_id"] == str(server_id.value)
    assert [
        (e.operation, e.outcome, e.community_id, e.target_type, e.target_id)
        for e in recorder.events
    ] == [
        (
            ops.SERVER_CREATE,
            Outcome.SUCCESS,
            community,
            ops.TARGET_SERVER,
            server_id.value,
        )
    ]
    assert recorder.events[0].actor_id is not None


def _create_whose_end_meets_outages(
    outages: int,
) -> tuple[TestClient, ClearCreationFailsRepository]:
    # The write that ends the creation meets ``outages`` pool timeouts (#4051)
    # before it is made (issue #4088). The sleep returns for one wait more than
    # the retry makes, so an extra attempt fails the test instead of parking it.
    servers = ClearCreationFailsRepository(
        *(sqlalchemy.exc.TimeoutError("QueuePool limit") for _ in range(outages))
    )
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=FakeUnitOfWork(servers=servers),
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25664),
            sleep=RecordingSleep(returns=3),
        ),
    )
    return _client(app), servers


def test_create_whose_end_met_an_outage_once_is_201_and_finished() -> None:
    client, servers = _create_whose_end_meets_outages(1)

    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())

    assert resp.status_code == 201
    assert resp.json()["creation_incomplete"] is False
    [server] = servers.by_id.values()
    assert server.creation_incomplete is False
    assert servers.clear_attempts == 2


def test_create_whose_end_met_an_outage_on_every_attempt_is_503_seed_failed() -> None:
    client, servers = _create_whose_end_meets_outages(3)

    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=_create_body())

    assert resp.status_code == 503
    assert resp.json()["reason"] == "seed_failed"
    [server] = servers.by_id.values()
    assert server.creation_incomplete is True
    assert servers.clear_attempts == 3


def test_create_that_lost_the_lock_before_its_row_is_503_lifecycle_lock_lost() -> None:
    # The creation's lifecycle lock was lost before the row's commit (issues
    # #3927, #4045): no server was created, so nothing is audited, and the
    # caller retries a transient fault.
    uow = FakeUnitOfWork()
    lock = FakeLifecycleLock()
    lock.checks_before_loss = 0
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25664),
            lifecycle_lock=lock,
        ),
        recorder=recorder,
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers", json=_create_body()
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    assert uow.commits == 0
    assert recorder.events == []


# Every door that names a server refuses a name with a control character or a
# lone surrogate (issue #3957). A JSON escape delivers either one.
@pytest.mark.parametrize(
    ("name", "reason"),
    [
        # The request rule refuses a NUL or a lone surrogate in any request
        # string first (issue #4520).
        pytest.param("a\x00b", "validation_error", id="nul"),
        pytest.param("a\x1b[2Jb", "invalid_server_name", id="esc"),
        # A name is at most 100 characters (issue #3915).
        pytest.param("a" * 101, "invalid_server_name", id="101-characters"),
        pytest.param("a\ud800b", "validation_error", id="lone-surrogate"),
    ],
)
def test_create_refuses_a_server_name(name: str, reason: str) -> None:
    uow = FakeUnitOfWork()
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25664),
        ),
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers",
        content=json.dumps({**_create_body(), "name": name}),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == reason
    assert uow.servers.by_id == {}


def test_create_takes_a_name_of_100_characters() -> None:
    # The longest name (issue #3915). It is counted in characters, not in UTF-8
    # bytes, and once trimmed, as it is stored.
    name = "\u3042" * 100
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=FakeUnitOfWork(),
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25664),
        ),
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers",
        json={**_create_body(), "name": f" {name} "},
    )
    assert resp.status_code == 201
    assert resp.json()["name"] == name


def test_the_web_ui_holds_the_name_limit() -> None:
    # The Web UI stops a longer name before it sends it (issues #3915, #4521).
    # The limit is not in the OpenAPI document, so the client mirrors it.
    limits = pathlib.Path(__file__).resolve().parents[3] / "webui/src/api/limits.ts"

    assert MAX_NAME_LENGTH == 100
    assert f"export const MAX_NAME_LENGTH = {MAX_NAME_LENGTH};" in limits.read_text()


def test_create_game_port_out_of_schema_bound_is_422() -> None:
    # A wildly invalid value (above 65535) fails schema validation before the use
    # case runs (issue #243).
    use_case = _FakeUseCase(result=None)
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers",
        json={**_create_body(), "game_port": 70000},
    )
    assert resp.status_code == 422
    assert use_case.calls == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerNotStoppedError, "server_not_stopped"),
        (ServerAssignedError, "server_assigned"),
        (ServerPartlyDeletedError, "deletion_incomplete"),
    ],
)
def test_update_of_a_server_that_is_not_quiescent_is_409_and_denied(
    error: type[Exception], reason: str
) -> None:
    # Running, still held by its stop's Worker (issue #3998), or past a failed
    # delete's prune (issue #4813): each refusal is audited (issue #5031).
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=error("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"name": "creative"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.SERVER_UPDATE, Outcome.DENIED)
    ]


_SERVER_ASSIGNED_DETAIL = (
    "The server is still assigned to a Worker until its final snapshot is taken. "
    "If the Worker refuses the snapshot, the server stays assigned until a retry "
    "succeeds or someone allowed to stop it releases it without the snapshot. Try "
    "again once it is released."
)


def test_update_of_a_server_a_worker_still_holds_is_409_server_assigned() -> None:
    # At rest, but the stop still holds its Worker for the final snapshot, which
    # would publish over the server.properties rewrite (issue #3998).
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=ServerAssignedError("x")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"name": "creative"},
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["reason"] == "server_assigned"
    assert body["detail"] == _SERVER_ASSIGNED_DETAIL


def test_update_snapshot_interval_below_floor_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=InvalidSnapshotIntervalError("60")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {"snapshot_interval_seconds": 60}},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_snapshot_interval"


def test_update_retired_backup_interval_key_is_422() -> None:
    # The FR-BAK-3 cadence moved to the general scheduler (#1840): a PATCH still
    # carrying ``backup_interval_hours`` is a 422 ``retired_config_key``.
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=RetiredConfigKeyError("backup_interval_hours")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {"backup_interval_hours": 6}},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "retired_config_key"


def test_update_invalid_memory_limit_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=InvalidMemoryLimitError("1")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {MEMORY_LIMIT_CONFIG_KEY: 1}},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_memory_limit"


def test_update_memory_limit_denied_without_permission_is_403() -> None:
    # Changing the memory limit (#705) is gated by server:update via the existing
    # changed-key gate; a caller lacking it is denied (issue #458 surface).
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=PermissionDeniedError("server:update")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {MEMORY_LIMIT_CONFIG_KEY: 2048}},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "forbidden"
    assert body["permission"] == "server:update"


def test_update_top_level_memory_limit_without_config_is_422() -> None:
    # A top-level ``memory_limit_mb`` without a ``config`` dict is rejected:
    # the update path does wholesale config replacement, so synthesizing a
    # config with only the memory-limit key would wipe every other key
    # (issue #2148).
    app = _app(member=True, allow=True, update=_FakeUseCase())
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"memory_limit_mb": 2048},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "memory_limit_requires_config"


def test_update_top_level_memory_limit_merges_when_config_present() -> None:
    # When a config dict is supplied without the key, the top-level alias is
    # merged in (issue #2148).
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.config = {**server.config, MEMORY_LIMIT_CONFIG_KEY: 4096}
    update = _FakeUseCase(result=server)
    app = _app(member=True, allow=True, update=update)
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{community}/servers/{uuid.uuid4()}",
        json={"memory_limit_mb": 4096, "config": {"motd": "hello"}},
    )
    assert resp.status_code == 200
    assert update.calls[0]["config"] == {
        "motd": "hello",
        MEMORY_LIMIT_CONFIG_KEY: 4096,
    }


def test_update_memory_limit_conflict_is_422() -> None:
    # When both the top-level field and config key are present with different
    # values, the endpoint rejects the request as ambiguous (issue #2148).
    app = _app(member=True, allow=True, update=_FakeUseCase())
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={
            "memory_limit_mb": 2048,
            "config": {MEMORY_LIMIT_CONFIG_KEY: 4096},
        },
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "memory_limit_conflict"


def test_update_memory_limit_same_in_both_locations_is_accepted() -> None:
    # When both the top-level field and config key are present with the same
    # value, the request is accepted (no ambiguity) — issue #2148.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.config = {**server.config, MEMORY_LIMIT_CONFIG_KEY: 2048}
    update = _FakeUseCase(result=server)
    app = _app(member=True, allow=True, update=update)
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{community}/servers/{uuid.uuid4()}",
        json={
            "memory_limit_mb": 2048,
            "config": {"motd": "hello", MEMORY_LIMIT_CONFIG_KEY: 2048},
        },
    )
    assert resp.status_code == 200
    assert update.calls[0]["config"] == {
        "motd": "hello",
        MEMORY_LIMIT_CONFIG_KEY: 2048,
    }


def test_update_invalid_cpu_allocation_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=InvalidCpuAllocationError("1")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {CPU_ALLOCATION_CONFIG_KEY: 1}},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_cpu_allocation"


def test_update_cpu_allocation_denied_without_permission_is_403() -> None:
    # Changing the CPU allocation (#722) is gated by server:update via the existing
    # changed-key gate; a caller lacking it is denied (issue #458 surface).
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=PermissionDeniedError("server:update")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {CPU_ALLOCATION_CONFIG_KEY: 2000}},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "forbidden"
    assert body["permission"] == "server:update"


def test_update_forwards_game_port() -> None:
    # The optional new game port is forwarded to the use case (issue #311).
    update = _FakeUseCase(result=_server_entity(community_id=uuid.uuid4()))
    app = _app(member=True, allow=True, update=update)
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 200
    assert update.calls[0]["game_port"] == 25570


def test_update_omitting_game_port_forwards_none() -> None:
    update = _FakeUseCase(result=_server_entity(community_id=uuid.uuid4()))
    app = _app(member=True, allow=True, update=update)
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"name": "creative"},
    )
    assert resp.status_code == 200
    assert update.calls[0]["game_port"] is None


def test_update_game_port_out_of_range_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=PortOutOfRangeError("70000")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "port_out_of_range"


def test_update_game_port_taken_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=PortAlreadyTakenError("25570")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "port_taken"


def test_update_game_port_properties_missing_is_409() -> None:
    # The server has no server.properties to rewrite, so the port change is
    # refused rather than republishing a file without rcon.password (#2623).
    # Working-set state, not request shape -> 409, like eula_not_accepted.
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(
            error=ServerPropertiesMissingError("server-id", committed=False)
        ),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_properties_missing"


def test_update_whose_properties_rewrite_would_pass_4_mib_is_413() -> None:
    # The rewrite would leave server.properties past 4 MiB, as written or after
    # the next start (issue #5125). It is refused before the commit, so nothing
    # changed and nothing is audited.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=FileTooLargeError("server-id")),
        recorder=recorder,
    )
    resp = _client(app).patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"
    assert recorder.events == []


def test_update_whose_rewrite_an_older_java_misreads_is_422() -> None:
    # A Java the server may run on would read a platform-managed key otherwise
    # once the rewrite lands (issue #5128): refused before the commit with the
    # reason and key the files API answers, so nothing is audited.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=PlatformManagedKeyError("resource-pack")),
        recorder=recorder,
    )
    resp = _client(app).patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {"zz": "ok"}},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_key"
    assert resp.json()["key"] == "resource-pack"
    assert recorder.events == []


def test_update_whose_properties_read_hit_a_store_outage_is_503() -> None:
    # The store failed the server.properties read the edit makes before its
    # commit (issue #5125): nothing changed, so it is the retryable 503 the
    # resource-pack assign answers for the same read (#3233), not audited.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=ServerFileStorageUnavailableError("server-id")),
        recorder=recorder,
    )
    resp = _client(app).patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {"motd": "hello"}},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert recorder.events == []


def test_update_game_port_seed_failure_is_503_and_audits_the_change() -> None:
    # The server.properties rewrite is deferred to after the commit (#1705), so the
    # new port stands despite the 503 and is audited as a success (issue #3483).
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    file_store = FakeFileStore(fail_write=True)
    file_store.files["server.properties"] = b"server-port=25565\nrcon.password=tok\n"
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        update=_real_update(uow, file_store=file_store),
        recorder=recorder,
    )
    resp = _client(app).patch(
        f"/api/communities/{community}/servers/{server_id}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "seed_failed"
    assert uow.commits == 1
    assert uow.servers.by_id[ServerId(server_id)].game_port == 25570
    assert [
        (e.operation, e.outcome, e.community_id, e.target_type, e.target_id)
        for e in recorder.events
    ] == [(ops.SERVER_UPDATE, Outcome.SUCCESS, community, ops.TARGET_SERVER, server_id)]
    assert recorder.events[0].actor_id is not None


class _VanishingPropertiesStore(FakeFileStore):
    """Serves server.properties to the pre-commit check, then reports it gone."""

    def __init__(self) -> None:
        super().__init__()
        self.files["server.properties"] = b"server-port=25565\nrcon.password=tok\n"

    async def read_file(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        rel_path: str,
        max_bytes: int | None = None,
    ) -> bytes:
        content = await super().read_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            max_bytes=max_bytes,
        )
        if rel_path == "server.properties":
            del self.files[rel_path]
        return content


def test_update_game_port_properties_vanishing_after_commit_is_audited() -> None:
    # The file passes the pre-commit check and is gone by the deferred rewrite
    # (#1705), so the port change is committed before the 409 (issue #3448). It
    # stands, so it is audited as the success path audits it; the audit row has
    # no detail column to mark the unwritten file, and the 409 tells the caller.
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        update=_real_update(uow, file_store=_VanishingPropertiesStore()),
        recorder=recorder,
    )
    resp = _client(app).patch(
        f"/api/communities/{community}/servers/{server_id}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_properties_missing"
    assert uow.commits == 1
    assert uow.servers.by_id[ServerId(server_id)].game_port == 25570
    assert [
        (e.operation, e.outcome, e.community_id, e.target_type, e.target_id)
        for e in recorder.events
    ] == [(ops.SERVER_UPDATE, Outcome.SUCCESS, community, ops.TARGET_SERVER, server_id)]
    assert recorder.events[0].actor_id is not None


def test_update_game_port_properties_missing_before_commit_is_not_audited() -> None:
    # The pre-commit check refuses (issue #2623), so nothing changed and nothing
    # is audited -- the event is for a committed change only (issue #3448).
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        update=_real_update(uow, file_store=FakeFileStore()),
        recorder=recorder,
    )
    resp = _client(app).patch(
        f"/api/communities/{community}/servers/{server_id}",
        json={"game_port": 25570},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_properties_missing"
    assert uow.commits == 0
    assert uow.servers.by_id[ServerId(server_id)].game_port is None
    assert recorder.events == []


def test_update_game_port_out_of_schema_bound_is_422() -> None:
    # A wildly invalid port is rejected at parse time (schema-bounded), before the
    # use case runs.
    update = _FakeUseCase(result=_server_entity(community_id=uuid.uuid4()))
    app = _app(member=True, allow=True, update=update)
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"game_port": 70000},
    )
    assert resp.status_code == 422
    assert update.calls == []


def test_update_forwards_authorize_callable() -> None:
    # The route hands the use case an ``authorize`` callable so the use case can
    # enforce the ``server:update`` permission gate.
    update = _FakeUseCase(result=_server_entity(community_id=uuid.uuid4()))
    app = _app(member=True, allow=True, update=update)
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"name": "creative"},
    )
    assert resp.status_code == 200
    assert callable(update.calls[0]["authorize"])


def test_update_permission_denied_is_403_with_permission_member() -> None:
    # A permission denial surfaces as 403 carrying the missing permission code in
    # the ``permission`` member (#425/#555).
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=PermissionDeniedError("server:update")),
    )
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {"motd": "hi"}},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "forbidden"
    assert body["permission"] == "server:update"


def _real_update(
    uow: FakeUnitOfWork, *, file_store: FakeFileStore | None = None
) -> UpdateServer:
    return UpdateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        file_store=file_store if file_store is not None else FakeFileStore(),
        port_range=PortRange(start=25565, end=25664),
    )


def test_update_empty_body_requires_server_update_403() -> None:
    # A no-op PATCH (empty body) touches nothing, but must still require
    # server:update (the conservative pre-#458 default). A member with no server
    # permissions (allow=False denies every authorize call) gets 403 naming
    # server:update — not a 200 that would leak server detail or act as a state
    # oracle (issue #458 review finding).
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    app = _app(member=True, allow=False, update=_real_update(uow))
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{community}/servers/{server_id}",
        json={},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "forbidden"
    assert body["permission"] == "server:update"
    assert uow.commits == 0


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        # The request rule refuses a NUL or a lone surrogate in any request
        # string first (issue #4520).
        pytest.param("a\x00b", "validation_error", id="nul"),
        pytest.param("a\x1b[2Jb", "invalid_server_name", id="esc"),
        # A name is at most 100 characters (issue #3915).
        pytest.param("a" * 101, "invalid_server_name", id="101-characters"),
        pytest.param("a\ud800b", "validation_error", id="lone-surrogate"),
    ],
)
def test_rename_refuses_a_server_name(name: str, reason: str) -> None:
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    app = _app(member=True, allow=True, update=_real_update(uow))
    resp = _client(app).patch(
        f"/api/communities/{community}/servers/{server_id}",
        content=json.dumps({"name": name}),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == reason
    assert uow.commits == 0
    assert uow.servers.by_id[ServerId(server_id)].name.value == "survival"


def test_rename_refuses_a_stored_name_the_rule_refuses_until_renamed() -> None:
    # A server stored before the rule keeps its name, but a save that sends it
    # back is refused like any other; a valid name fixes it (issue #3957).
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    legacy = _server_entity(community_id=community, server_id=server_id)
    legacy.name = ServerName.stored("legacy\nname")
    uow.servers.seed(legacy)
    client = _client(_app(member=True, allow=True, update=_real_update(uow)))
    url = f"/api/communities/{community}/servers/{server_id}"

    resent = client.patch(url, json={"name": "legacy\nname"})
    assert resent.status_code == 422
    assert resent.json()["reason"] == "invalid_server_name"

    renamed = client.patch(url, json={"name": "legacy name"})
    assert renamed.status_code == 200
    assert uow.servers.by_id[ServerId(server_id)].name.value == "legacy name"


def test_update_no_op_config_requires_server_update_403() -> None:
    # A config that round-trips identical to the current config has an empty
    # changed-key set, but the PATCH still requires server:update (issue #458).
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    app = _app(member=True, allow=False, update=_real_update(uow))
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{community}/servers/{server_id}",
        json={"config": {"motd": "hi"}},
    )
    assert resp.status_code == 403
    body = resp.json()
    assert body["reason"] == "forbidden"
    assert body["permission"] == "server:update"
    assert uow.commits == 0


def test_update_non_member_gets_404() -> None:
    # Layer-1 membership is still enforced at the edge: a non-member gets 404
    # (no existence signal) before the use-case gate (issue #458).
    app = _app(member=False, allow=True, update=_FakeUseCase())
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"name": "creative"},
    )
    assert resp.status_code == 404


@pytest.mark.parametrize(
    ("route", "operation"),
    [
        ("/api/communities/{c}/servers/{s}", ops.SERVER_DELETE),
        ("/api/admin/communities/{c}/servers/{s}", ops.SERVER_ADMIN_DELETE),
    ],
    ids=["member", "admin"],
)
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerNotStoppedError, "server_not_stopped"),
        (ServerAssignedError, "server_assigned"),
    ],
)
def test_delete_of_a_running_or_assigned_server_is_409_and_denied(
    route: str, operation: str, error: type[Exception], reason: str
) -> None:
    # Running, or still held by its stop's Worker (issue #3852): the member and
    # the admin route both audit the refusal (issue #5043).
    admin = make_user(is_platform_admin=True)
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        delete=_FakeUseCase(error=error("x")),
        recorder=recorder,
    )
    _shared_app.dependency_overrides[get_current_user] = lambda: admin
    client = _client(app)
    resp = client.delete(route.format(c=community, s=server_id))
    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [
        (e.operation, e.outcome, e.actor_id, e.community_id, e.target_type, e.target_id)
        for e in recorder.events
    ] == [
        (
            operation,
            Outcome.DENIED,
            admin.id.value,
            community,
            ops.TARGET_SERVER,
            server_id,
        )
    ]


def test_read_missing_server_is_404() -> None:
    app = _app(
        member=True, allow=True, read=_FakeUseCase(error=ServerNotFoundError("x"))
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_delete_storage_unavailable_is_503_with_reason() -> None:
    # The mandatory final-snapshot pack (#777) drives object-store writes; a
    # store outage there is a transient backend fault, so the fail-closed delete
    # surfaces 503 storage_unavailable rather than a generic 500 (issue #2378).
    app = _app(
        member=True,
        allow=True,
        delete=_FakeUseCase(error=BackupStorageUnavailableError("x")),
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_delete_success_is_204() -> None:
    app = _app(member=True, allow=True, delete=_FakeUseCase())
    client = _client(app)
    resp = client.delete(f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}")
    assert resp.status_code == 204


def test_delete_of_a_server_a_worker_still_holds_is_409_server_assigned() -> None:
    # A stop holds its Worker until the final snapshot settles and the server is
    # released; until then the delete is refused (#1704). That can last until the
    # reconciler's release, so it is its own reason, not the retry-soon
    # ``server_busy`` of a lock timeout (issue #3852), and its detail says what
    # to do.
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    server = _server_entity(community_id=community, server_id=server_id)
    server.assigned_worker_id = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    store = FakeBackupArchiveStore()
    app = _app(
        member=True,
        allow=True,
        delete=DeleteServer(uow=uow, backup_store=store),
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{community}/servers/{server_id}")
    assert resp.status_code == 409
    body = resp.json()
    assert body["reason"] == "server_assigned"
    # The same detail every door answers: neutral, not specific to delete (#3998).
    assert body["detail"] == _SERVER_ASSIGNED_DETAIL
    assert store.pruned == []
    assert server.id in uow.servers.by_id


class _HeldLifecycleLock(LifecycleLock):
    """A server lock another lifecycle operation holds past the acquire budget.

    Gives up the way PgLifecycleLock's bounded acquire does (issue #876).
    """

    def hold(
        self, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[HeldLifecycleLock]:
        raise ServerBusyError(str(server_id.value))


def test_delete_while_the_server_lock_is_held_is_409_server_busy() -> None:
    # A lock timeout stays the transient ``server_busy`` the caller retries
    # (issue #876); only a held assignment answers ``server_assigned`` (#3852).
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    app = _app(
        member=True,
        allow=True,
        delete=DeleteServer(
            uow=uow,
            backup_store=FakeBackupArchiveStore(),
            lifecycle_lock=_HeldLifecycleLock(),
        ),
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{community}/servers/{server_id}")
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_busy"


def test_delete_that_lost_the_server_lock_is_503_lifecycle_lock_lost() -> None:
    # The lock was lost mid-delete (issue #3927): the delete stopped before its
    # next write, a transient fault the caller retries, not a conflict.
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    lock = FakeLifecycleLock()
    lock.checks_before_loss = 0
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        delete=DeleteServer(
            uow=uow, backup_store=FakeBackupArchiveStore(), lifecycle_lock=lock
        ),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.delete(f"/api/communities/{community}/servers/{server_id}")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    # Lost in the prune's fence, before anything was removed: the attempt changed
    # nothing, so it is not audited (issue #3961).
    assert recorder.events == []


class _ArchiveDeleteUnavailableStore(FakeBackupArchiveStore):
    """A store that goes down at the archive deletes, after the prune."""

    async def delete(
        self, *, community_id: ServersCommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        raise BackupStorageUnavailableError(str(server_id.value))


def _delete_failure_warning(caplog: pytest.LogCaptureFixture) -> str:
    [record] = [
        r
        for r in caplog.records
        if r.name == "mc_server_dashboard_api.servers.application.manage_server"
    ]
    assert record.levelno == logging.WARNING
    return record.getMessage()


def test_delete_that_fails_after_its_prune_audits_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The store failed after the working set was pruned and before the row
    # delete (issue #3961): Storage changed and the row stays, so the attempt is
    # audited as an error, and the response is the one the failure always had.
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    store = _ArchiveDeleteUnavailableStore()
    store.archives.add("old")
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        delete=DeleteServer(uow=uow, backup_store=store),
        recorder=recorder,
    )
    with caplog.at_level(logging.WARNING):
        resp = _client(app).delete(f"/api/communities/{community}/servers/{server_id}")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert store.pruned == [ServerId(server_id)]
    assert ServerId(server_id) in uow.servers.by_id
    assert [
        (e.operation, e.outcome, e.community_id, e.target_type, e.target_id)
        for e in recorder.events
    ] == [(ops.SERVER_DELETE, Outcome.ERROR, community, ops.TARGET_SERVER, server_id)]
    # The row has no detail column, so the steps the delete completed are logged.
    assert "after: working-set prune started, working-set prune finished;" in (
        _delete_failure_warning(caplog)
    )


def test_delete_that_loses_the_lock_after_its_archive_deletes_audits_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The lock was lost after the archive deletes and before the row delete
    # (issue #3961): recorded as the same error, and answered 503 as before.
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    store = FakeBackupArchiveStore()
    store.archives.update({"a", "b"})
    lock = FakeLifecycleLock()
    # The prune's fence and one check per archive pass; the row delete's fails.
    lock.checks_before_loss = 3
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        delete=DeleteServer(uow=uow, backup_store=store, lifecycle_lock=lock),
        recorder=recorder,
    )
    with caplog.at_level(logging.WARNING):
        resp = _client(app).delete(f"/api/communities/{community}/servers/{server_id}")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    assert store.archives == set()
    assert ServerId(server_id) in uow.servers.by_id
    assert [
        (e.operation, e.outcome, e.community_id, e.target_type, e.target_id)
        for e in recorder.events
    ] == [(ops.SERVER_DELETE, Outcome.ERROR, community, ops.TARGET_SERVER, server_id)]
    assert (
        "after: working-set prune started, working-set prune finished, "
        "archive a deleted, archive b deleted;"
    ) in _delete_failure_warning(caplog)


def test_read_server_carries_backup_retention_policy() -> None:
    # The scheduled-backup retention policy is readable on the server read
    # path (issue #1841); null while unconfigured.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.backup_retention = {"keep_last": 3}
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    assert resp.json()["backup_retention"] == {"keep_last": 3}


def test_read_server_backup_retention_null_when_unconfigured() -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    assert resp.json()["backup_retention"] is None


@pytest.mark.parametrize(
    ("crashed_at", "not_restarted"),
    [
        (_NOW + dt.timedelta(minutes=1), True),
        # The row was written after the crash: the reconciler restarts it once.
        (_NOW - dt.timedelta(minutes=1), False),
    ],
    ids=["crash-newest", "row-written-since"],
)
def test_read_server_carries_the_last_crash(
    crashed_at: dt.datetime, not_restarted: bool
) -> None:
    # The last crash's reason and detail are readable on the server read path
    # (issue #3281), so a page loaded after the crash can explain it, and so is
    # whether the reconciler leaves it crashed.
    community = uuid.uuid4()
    server = _server_entity(
        community_id=community,
        desired=DesiredState.RUNNING,
        observed=ObservedState.CRASHED,
    )
    server.observed_at = crashed_at
    server.crash_reason = CrashReason.FORGE_INSTALL_OUT_OF_MEMORY
    server.crash_detail = "installer ran out of memory"
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert (
        body["crash_reason"],
        body["crash_detail"],
        body["crash_not_restarted"],
    ) == ("forge_install_out_of_memory", "installer ran out of memory", not_restarted)


def test_read_server_last_crash_null_without_one() -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert (
        body["crash_reason"],
        body["crash_detail"],
        body["crash_not_restarted"],
    ) == (None, None, False)


@pytest.mark.parametrize(
    ("refusal", "carried"),
    [
        (FinalSnapshotRefusal.BUSY, "busy"),
        (FinalSnapshotRefusal.UNAVAILABLE, "unavailable"),
        (None, None),
    ],
    ids=["busy", "unavailable", "none"],
)
def test_read_server_carries_the_final_snapshot_refusal(
    refusal: FinalSnapshotRefusal | None, carried: str | None
) -> None:
    # Issue #4054: a page loaded while a stop is held by a refused final
    # snapshot can tell why the server is still held.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.assigned_worker_id = WorkerId(uuid.uuid4())
    server.final_snapshot_refusal = refusal
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    assert resp.json()["final_snapshot_refusal"] == carried


@pytest.mark.parametrize("failed", [True, False], ids=["failed", "none"])
def test_read_server_carries_the_failed_final_snapshot(failed: bool) -> None:
    # Issue #3977: anyone who opens the server later sees why its last world was
    # not stored, and which Worker still holds it.
    community, worker = uuid.uuid4(), uuid.uuid4()
    server = _server_entity(community_id=community)
    if failed:
        server.final_snapshot_failure = FinalSnapshotFailure(
            reason="transfer_failed", worker_id=WorkerId(worker)
        )
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert (
        body["final_snapshot_failure"],
        body["final_snapshot_failed_worker_id"],
    ) == (("transfer_failed", str(worker)) if failed else (None, None))


@pytest.mark.parametrize("held", ["refused", "corrupt", "none"])
def test_read_server_carries_the_working_set_condition(held: str) -> None:
    # Issue #900: anyone who opens the server sees that its snapshots are
    # refused, and the lost files the refusal named. A corrupt set's refusal
    # names no files.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.working_set_condition = {
        "refused": WorkingSetCondition(
            reason=WorkingSetConditionReason.INCOMPLETE,
            affected_count=2,
            directories=(
                MissingRegionDirectory(
                    directory="world/region", missing=("r.0.0.mca", "r.0.1.mca")
                ),
            ),
            truncated=True,
        ),
        "corrupt": WorkingSetCondition(reason=WorkingSetConditionReason.CORRUPT),
        "none": None,
    }[held]
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    resp = _client(app).get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    assert (
        resp.json()["working_set_condition"]
        == {
            "refused": {
                "reason": "working_set_incomplete",
                "affected_count": 2,
                "directories": [
                    {"directory": "world/region", "missing": ["r.0.0.mca", "r.0.1.mca"]}
                ],
                "truncated": True,
            },
            "corrupt": {
                "reason": "working_set_corrupt",
                "affected_count": None,
                "directories": None,
                "truncated": None,
            },
            "none": None,
        }[held]
    )


@pytest.mark.parametrize("incomplete", [True, False], ids=["unfinished", "finished"])
def test_read_server_carries_whether_its_creation_finished(incomplete: bool) -> None:
    # Issue #4065: a server whose create seed or import stopped part-way cannot
    # start, and the read says so.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.creation_incomplete = incomplete
    app = _app(member=True, allow=True, read=_FakeUseCase(result=server))
    resp = _client(app).get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    assert resp.json()["creation_incomplete"] is incomplete


def test_create_answers_a_finished_creation() -> None:
    # The row is created unfinished and ends its creation with the last seed
    # write; the 201 is the server as it then stands.
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=FakeUnitOfWork(),
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25664),
        ),
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers", json=_create_body()
    )
    assert resp.status_code == 201
    assert resp.json()["creation_incomplete"] is False


# --- config payload bounds (issue #94) -------------------------------------

# The bytes a config without a memory limit is counted as if it carried the
# widest (issue #5082).
_WIDEST_MEMORY_LIMIT = len(f', "{MEMORY_LIMIT_CONFIG_KEY}": {MEMORY_LIMIT_CEILING_MB}')


def test_create_at_size_bound_is_accepted(body_credential: dict[str, str]) -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    app = _app(member=True, allow=True, create=_FakeUseCase(result=server))
    client = _client(app)
    # The widest memory limit counts toward the bound (issue #5082).
    overhead = len('{"k": ""}') + _WIDEST_MEMORY_LIMIT
    body = _create_body()
    body["config"] = {"k": "a" * (MAX_CONFIG_BYTES - overhead)}
    resp = client.post(
        f"/api/communities/{community}/servers", json=body, headers=body_credential
    )
    assert resp.status_code == 201


def test_create_over_size_bound_is_422_too_large(
    body_credential: dict[str, str],
) -> None:
    app = _app(member=True, allow=True, create=_FakeUseCase())
    client = _client(app)
    body = _create_body()
    body["config"] = {"k": "a" * (MAX_CONFIG_BYTES + 1)}
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers", json=body, headers=body_credential
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_too_large"


def test_create_deeply_nested_config_is_422_invalid_shape() -> None:
    app = _app(member=True, allow=True, create=_FakeUseCase())
    client = _client(app)
    node: dict[str, object] = {"leaf": 1}
    for _ in range(MAX_CONFIG_DEPTH):
        node = {"nested": node}
    body = _create_body()
    body["config"] = node
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=body)
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_invalid_shape"


def test_create_non_object_config_is_422_invalid_shape() -> None:
    app = _app(member=True, allow=True, create=_FakeUseCase())
    client = _client(app)
    body = _create_body()
    body["config"] = ["not", "an", "object"]
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=body)
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_invalid_shape"


def test_create_null_config_is_422_invalid_shape() -> None:
    # Create reads ``"config": null`` as a value, not as an omitted field, and
    # refuses it as not an object (issue #3063, DATABASE.md Section 7).
    use_case = _FakeUseCase()
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    body = _create_body()
    body["config"] = None
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=body)
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_invalid_shape"
    assert use_case.calls == []


def test_create_null_config_value_is_422_null_value() -> None:
    app = _app(member=True, allow=True, create=_FakeUseCase())
    client = _client(app)
    body = _create_body()
    body["config"] = {"motd": None}
    resp = client.post(f"/api/communities/{uuid.uuid4()}/servers", json=body)
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_null_value"


def test_update_over_size_bound_is_422_too_large(
    body_credential: dict[str, str],
) -> None:
    app = _app(member=True, allow=True, update=_FakeUseCase())
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {"k": "a" * (MAX_CONFIG_BYTES + 1)}},
        headers=body_credential,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_too_large"


def test_update_deeply_nested_config_is_422_invalid_shape() -> None:
    app = _app(member=True, allow=True, update=_FakeUseCase())
    client = _client(app)
    node: dict[str, object] = {"leaf": 1}
    for _ in range(MAX_CONFIG_DEPTH):
        node = {"nested": node}
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": node},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_invalid_shape"


def test_update_non_object_config_is_422_invalid_shape() -> None:
    app = _app(member=True, allow=True, update=_FakeUseCase())
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": "not-an-object"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_invalid_shape"


def test_update_null_config_leaves_the_stored_config() -> None:
    # On the PATCH a ``null`` field is an omitted one, so ``"config": null``
    # changes nothing; ``{}`` is how a caller clears the config (issue #3063,
    # DATABASE.md Section 7).
    community = uuid.uuid4()
    server_id = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server_entity(community_id=community, server_id=server_id))
    app = _app(member=True, allow=True, update=_real_update(uow))
    resp = _client(app).patch(
        f"/api/communities/{community}/servers/{server_id}",
        json={"config": None},
    )
    assert resp.status_code == 200
    assert resp.json()["config"] == {"motd": "hi"}
    assert uow.servers.by_id[ServerId(server_id)].config == {"motd": "hi"}


def test_update_null_config_value_is_422_null_value() -> None:
    app = _app(member=True, allow=True, update=_FakeUseCase())
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        json={"config": {"motd": None}},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "config_null_value"


def test_create_lone_surrogate_config_is_422_validation_error() -> None:
    # The wire form of the offending body: ``json.dumps`` escapes the unpaired
    # surrogate as ``\ud800``, which is valid JSON and decodes back to the lone
    # surrogate server-side (issue #2838). ``content=`` rather than ``json=``
    # because the test client encodes its own payload as UTF-8, which is
    # precisely what this value cannot survive. The request rule refuses it
    # before the config bounds see it (issue #4520).
    app = _app(member=True, allow=True, create=_FakeUseCase())
    client = _client(app)
    body = _create_body()
    body["config"] = {"motd": "hi \ud800"}
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers",
        content=json.dumps(body).encode(),
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    # The Web UI names a config lone surrogate by this entry.
    assert [(e["type"], e["loc"]) for e in resp.json()["errors"]] == [
        ("string_unicode", ["body", "config", "motd"])
    ]


def test_update_lone_surrogate_config_is_422_validation_error() -> None:
    app = _app(member=True, allow=True, update=_FakeUseCase())
    client = _client(app)
    resp = client.patch(
        f"/api/communities/{uuid.uuid4()}/servers/{uuid.uuid4()}",
        content=json.dumps({"config": {"motd": "hi \ud800"}}).encode(),
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert [(e["type"], e["loc"]) for e in resp.json()["errors"]] == [
        ("string_unicode", ["body", "config", "motd"])
    ]


def test_update_at_size_bound_is_accepted(body_credential: dict[str, str]) -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    app = _app(member=True, allow=True, update=_FakeUseCase(result=server))
    client = _client(app)
    # The widest memory limit counts toward the bound (issue #5082).
    overhead = len('{"k": ""}') + _WIDEST_MEMORY_LIMIT
    resp = client.patch(
        f"/api/communities/{community}/servers/{uuid.uuid4()}",
        json={"config": {"k": "a" * (MAX_CONFIG_BYTES - overhead)}},
        headers=body_credential,
    )
    assert resp.status_code == 200


# The bound holds for the config the row stores (issue #5082): one that is past
# it once the memory limit is added, or once jsonb prints each 1e300 with its
# 301 digits, is refused.
_AT_BOUND_AS_SENT = {"k": "a" * (MAX_CONFIG_BYTES - len('{"k": ""}'))}
_AS_JSONB_READS = {"k": [1e300] * 300}


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"config": _AT_BOUND_AS_SENT}, id="default"),
        pytest.param(
            {"config": _AT_BOUND_AS_SENT, "memory_limit_mb": 2048}, id="alias"
        ),
        pytest.param({"config": _AS_JSONB_READS}, id="jsonb"),
    ],
)
def test_create_of_a_config_stored_past_the_bound_is_422_too_large(
    fields: dict[str, object], body_credential: dict[str, str]
) -> None:
    uow = FakeUnitOfWork()
    app = _app(
        member=True,
        allow=True,
        create=CreateServer(
            uow=uow,
            clock=FakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=FakeFileStore(),
            port_range=PortRange(start=25565, end=25664),
            default_memory_limit_mb=2048,
        ),
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers",
        json={**_create_body(), **fields},
        headers=body_credential,
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["reason"] == "config_too_large"
    assert uow.servers.by_id == {}


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param(
            {"config": _AT_BOUND_AS_SENT, "memory_limit_mb": 2048}, id="alias"
        ),
        pytest.param({"config": _AS_JSONB_READS}, id="jsonb"),
    ],
)
def test_update_to_a_config_stored_past_the_bound_is_422_too_large(
    fields: dict[str, object], body_credential: dict[str, str]
) -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    app = _app(member=True, allow=True, update=_real_update(uow))
    resp = _client(app).patch(
        f"/api/communities/{community}/servers/{server.id.value}",
        json=fields,
        headers=body_credential,
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["reason"] == "config_too_large"
    assert uow.servers.by_id[server.id].config == {"motd": "hi"}
    assert uow.commits == 0


# --- per-resource grant + cross-community isolation (real checker) ----------


def _real_authz_app(
    *,
    user_id: uuid.UUID,
    authz_uow: FakeAuthzUnitOfWork,
    read_uow: FakeUnitOfWork,
) -> object:
    """App wired with the real role+grant checker and a real ReadServer use case."""

    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user()
    user.id = type(user.id)(user_id)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_membership_visibility] = lambda: (
        RepositoryMembershipVisibility(authz_uow)
    )
    app.dependency_overrides[get_permission_checker] = lambda: (
        RoleGrantPermissionChecker(authz_uow)
    )
    app.dependency_overrides[get_read_server] = lambda: ReadServer(uow=read_uow)
    return app


def test_grant_on_one_server_opens_exactly_that_server() -> None:
    user_id = uuid.uuid4()
    community = uuid.uuid4()
    server_x = uuid.uuid4()
    server_y = uuid.uuid4()

    authz_uow = FakeAuthzUnitOfWork()
    user = UserId(user_id)
    com = CommunityId(community)
    # Member with no role permissions, but a per-resource grant on server X only.
    authz_uow.add_role(user, com, set())
    authz_uow.add_grant(user, com, "server", server_x, {Permission("server:read")})

    read_uow = FakeUnitOfWork()
    read_uow.servers.seed(_server_entity(community_id=community, server_id=server_x))
    read_uow.servers.seed(
        _server_entity(community_id=community, server_id=server_y, name="other")
    )

    app = _real_authz_app(user_id=user_id, authz_uow=authz_uow, read_uow=read_uow)
    client = _client(app)

    opened = client.get(f"/api/communities/{community}/servers/{server_x}")
    assert opened.status_code == 200
    assert opened.json()["id"] == str(server_x)

    blocked = client.get(f"/api/communities/{community}/servers/{server_y}")
    assert blocked.status_code == 403


def test_server_in_community_a_is_invisible_through_community_b() -> None:
    user_id = uuid.uuid4()
    community_a = uuid.uuid4()
    community_b = uuid.uuid4()
    server_in_a = uuid.uuid4()

    authz_uow = FakeAuthzUnitOfWork()
    user = UserId(user_id)
    # The user is a member of B with full server:read there, but not of A.
    authz_uow.add_role(user, CommunityId(community_b), {Permission("server:read")})

    read_uow = FakeUnitOfWork()
    read_uow.servers.seed(
        _server_entity(community_id=community_a, server_id=server_in_a)
    )

    app = _real_authz_app(user_id=user_id, authz_uow=authz_uow, read_uow=read_uow)
    client = _client(app)

    # Through B's route (the user is a member there) the A server does not exist.
    resp = client.get(f"/api/communities/{community_b}/servers/{server_in_a}")
    assert resp.status_code == 404

    # Through A's route the user is a non-member -> 404 (no existence signal).
    resp = client.get(f"/api/communities/{community_a}/servers/{server_in_a}")
    assert resp.status_code == 404


# --- join_hostname (issue #956) --------------------------------------------


def test_read_server_join_hostname_when_relay_enabled() -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community, slug="amber-falcon-42")
    use_case = _FakeUseCase(result=server)
    app = _app(
        member=True,
        allow=True,
        read=use_case,
        join_config=JoinHostnameConfig(enabled=True, base_domain="mc.example.com"),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    assert resp.json()["join_hostname"] == "amber-falcon-42.mc.example.com"


def test_read_server_join_hostname_null_when_relay_disabled() -> None:
    community = uuid.uuid4()
    server = _server_entity(community_id=community, slug="amber-falcon-42")
    use_case = _FakeUseCase(result=server)
    app = _app(
        member=True,
        allow=True,
        read=use_case,
        join_config=JoinHostnameConfig(enabled=False, base_domain=None),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    assert resp.json()["join_hostname"] is None


# --- bedrock_address / bedrock_port (issue #1541) ---------------------------


def _bedrock_server(community: uuid.UUID, *, bedrock_port: int | None) -> Server:
    server = _server_entity(community_id=community)
    server.bedrock_port = bedrock_port
    return server


def test_read_server_bedrock_fields_when_gate_on_and_port_allocated() -> None:
    community = uuid.uuid4()
    server = _bedrock_server(community, bedrock_port=19132)
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(result=server),
        join_config=JoinHostnameConfig(
            enabled=True, base_domain="mc.example.com", bedrock_enabled=True
        ),
        bedrock=_bedrock_joinability(_geyser_plugin(server.id, enabled=True)),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    # The Bedrock address is the bare base domain (no slug): Bedrock routes by
    # destination UDP port, not hostname.
    assert body["bedrock_address"] == "mc.example.com"
    assert body["bedrock_port"] == 19132


def test_read_server_bedrock_fields_null_without_port() -> None:
    community = uuid.uuid4()
    server = _bedrock_server(community, bedrock_port=None)
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(result=server),
        join_config=JoinHostnameConfig(
            enabled=True, base_domain="mc.example.com", bedrock_enabled=True
        ),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bedrock_address"] is None
    assert body["bedrock_port"] is None


def test_read_server_bedrock_fields_null_when_capability_off() -> None:
    # A port allocated while the gate was on is not surfaced once the Bedrock
    # capability is off: non-None fields are the UI's joinable switch.
    community = uuid.uuid4()
    server = _bedrock_server(community, bedrock_port=19132)
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(result=server),
        join_config=JoinHostnameConfig(
            enabled=True, base_domain="mc.example.com", bedrock_enabled=False
        ),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bedrock_address"] is None
    assert body["bedrock_port"] is None


def test_read_server_bedrock_fields_null_when_relay_disabled() -> None:
    community = uuid.uuid4()
    server = _bedrock_server(community, bedrock_port=19132)
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(result=server),
        join_config=JoinHostnameConfig(
            enabled=False, base_domain=None, bedrock_enabled=True
        ),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bedrock_address"] is None
    assert body["bedrock_port"] is None


# --- bedrock_address / bedrock_port gated on an ENABLED Geyser (issue #1555) -


def _bedrock_join_config() -> JoinHostnameConfig:
    return JoinHostnameConfig(
        enabled=True, base_domain="mc.example.com", bedrock_enabled=True
    )


def test_read_server_bedrock_fields_null_when_sole_geyser_disabled() -> None:
    # bedrock_port stays allocated (TogglePlugin never releases it), but the
    # response must not advertise an address nothing is listening on.
    community = uuid.uuid4()
    server = _bedrock_server(community, bedrock_port=19132)
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(result=server),
        join_config=_bedrock_join_config(),
        bedrock=_bedrock_joinability(_geyser_plugin(server.id, enabled=False)),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bedrock_address"] is None
    assert body["bedrock_port"] is None


def test_read_server_bedrock_fields_restored_when_geyser_reenabled() -> None:
    community = uuid.uuid4()
    server = _bedrock_server(community, bedrock_port=19132)
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(result=server),
        join_config=_bedrock_join_config(),
        bedrock=_bedrock_joinability(_geyser_plugin(server.id, enabled=True)),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bedrock_address"] == "mc.example.com"
    assert body["bedrock_port"] == 19132


def test_read_server_bedrock_fields_unaffected_when_one_of_two_geyser_copies() -> None:
    # A stray second Geyser jar (e.g. installed then re-uploaded) disabled, next
    # to the enabled copy actually serving Bedrock: the server is still
    # Bedrock-joinable as long as at least one copy is enabled.
    community = uuid.uuid4()
    server = _bedrock_server(community, bedrock_port=19132)
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(result=server),
        join_config=_bedrock_join_config(),
        bedrock=_bedrock_joinability(
            _geyser_plugin(server.id, enabled=True, rel_path="plugins/Geyser.jar"),
            _geyser_plugin(
                server.id, enabled=False, rel_path="plugins/Geyser.jar.old.disabled"
            ),
        ),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["bedrock_address"] == "mc.example.com"
    assert body["bedrock_port"] == 19132


def test_list_servers_bedrock_fields_reflect_per_server_geyser_state() -> None:
    # The batched list-endpoint gate (issue #1555): one server's Geyser is
    # enabled, the other's is disabled, both retain a bedrock_port -- the
    # response must classify each independently from a single batched lookup.
    community = uuid.uuid4()
    enabled_server = _bedrock_server(community, bedrock_port=19132)
    disabled_server = _bedrock_server(community, bedrock_port=19133)
    repo = FakePluginRepository()
    repo.seed(_geyser_plugin(enabled_server.id, enabled=True))
    repo.seed(_geyser_plugin(disabled_server.id, enabled=False))
    app = _app(
        member=True,
        allow=True,
        list_=_FakeUseCase(result=[enabled_server, disabled_server]),
        join_config=_bedrock_join_config(),
        bedrock=BedrockJoinability(uow=FakeUnitOfWork(plugins=repo)),
    )
    client = _client(app)
    resp = client.get(f"/api/communities/{community}/servers")
    assert resp.status_code == 200
    by_id = {row["id"]: row for row in resp.json()}
    assert by_id[str(enabled_server.id.value)]["bedrock_address"] == "mc.example.com"
    assert by_id[str(enabled_server.id.value)]["bedrock_port"] == 19132
    assert by_id[str(disabled_server.id.value)]["bedrock_address"] is None
    assert by_id[str(disabled_server.id.value)]["bedrock_port"] is None


# --- has_enabled_backup_schedule (issue #4167) --------------------------------


def _schedule(
    server_id: ServerId,
    *,
    name: str,
    enabled: bool,
    action: ScheduleAction = ScheduleAction.BACKUP,
) -> Schedule:
    return Schedule(
        id=ScheduleId.new(),
        server_id=server_id,
        name=name,
        action=action,
        cadence=Cadence.from_interval(3600),
        enabled=enabled,
        created_at=_NOW,
        updated_at=_NOW,
        only_when_running=True if action is ScheduleAction.BACKUP else None,
        next_run_at=_NOW if enabled else None,
    )


def test_server_read_says_whether_a_backup_schedule_is_enabled() -> None:
    # The keep-all warning's signal for a member without schedule:read: an
    # enabled backup schedule sets it; a disabled one, or an enabled schedule
    # of another action, does not.
    community = uuid.uuid4()
    backing_up = _server_entity(community_id=community, name="a", slug="a")
    paused = _server_entity(community_id=community, name="b", slug="b")
    bare = _server_entity(community_id=community, name="c", slug="c")
    schedules = FakeScheduleRepository()
    schedules.seed(_schedule(backing_up.id, name="nightly", enabled=True))
    schedules.seed(_schedule(backing_up.id, name="hourly", enabled=False))
    schedules.seed(_schedule(paused.id, name="nightly", enabled=False))
    schedules.seed(
        _schedule(
            paused.id, name="restart", enabled=True, action=ScheduleAction.RESTART
        )
    )
    expected = {backing_up.id: True, paused.id: False, bare.id: False}
    gate = EnabledBackupSchedules(uow=FakeUnitOfWork(schedules=schedules))

    app = _app(
        member=True,
        allow=True,
        list_=_FakeUseCase(result=[backing_up, paused, bare]),
        backup_schedules=gate,
    )
    listed = _client(app).get(f"/api/communities/{community}/servers")
    assert listed.status_code == 200
    assert {row["id"]: row["has_enabled_backup_schedule"] for row in listed.json()} == {
        str(server_id.value): flag for server_id, flag in expected.items()
    }

    for server in (backing_up, paused, bare):
        app = _app(
            member=True,
            allow=True,
            read=_FakeUseCase(result=server),
            backup_schedules=gate,
        )
        read = _client(app).get(
            f"/api/communities/{community}/servers/{server.id.value}"
        )
        assert read.status_code == 200
        assert read.json()["has_enabled_backup_schedule"] is expected[server.id]
