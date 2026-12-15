"""Endpoint tests for the catalog routes (issue #1163).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies:

- the two-layer gate per route (non-member -> 404, member-without-permission ->
  403, authorized member -> 2xx);
- domain-error -> HTTP-code mapping (unsupported_server_type 422,
  catalog_upstream_failed 502, server_unsettled 409, checksum_mismatch 502, etc.);
- correct status codes for each catalog endpoint.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import Outcome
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
    get_catalog_provider,
    get_create_server,
    get_current_user,
    get_get_catalog_project,
    get_install_from_catalog,
    get_membership_visibility,
    get_permission_checker,
    get_search_catalog,
)
from mc_server_dashboard_api.servers.adapters.modrinth_catalog import ModrinthCatalog
from mc_server_dashboard_api.servers.application.catalog import (
    GetCatalogProject,
    SearchCatalog,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogProject,
    CatalogSearchResponse,
    CatalogSearchResult,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    CatalogProjectNotFoundError,
    CatalogUpstreamFailedError,
    InvalidFilePathError,
    LifecycleLockLostError,
    PluginCacheStorageUnavailableError,
    PortAlreadyTakenError,
    PortRangeExhaustedError,
    ServerAssignedError,
    ServerFilesUnsettledError,
    ServerPartlyDeletedError,
    UnsupportedPluginServerTypeError,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServerCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError as VersionCatalogUnavailableError,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import FakeUnitOfWork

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


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _app(
    *,
    member: bool,
    allow: bool,
    search: _FakeUseCase | None = None,
    get_project: _FakeUseCase | None = None,
    install: _FakeUseCase | None = None,
    create: _FakeUseCase | None = None,
    recorder: RecordingAuditRecorder | None = None,
) -> object:
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    if search is not None:
        app.dependency_overrides[get_search_catalog] = lambda: search
    if get_project is not None:
        app.dependency_overrides[get_get_catalog_project] = lambda: get_project
    if install is not None:
        app.dependency_overrides[get_install_from_catalog] = lambda: install
    if create is not None:
        app.dependency_overrides[get_create_server] = lambda: create
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return app


def _url(community: uuid.UUID, server: uuid.UUID, suffix: str = "") -> str:
    return f"/api/communities/{community}/servers/{server}/catalog{suffix}"


def _create_body() -> dict[str, object]:
    return {
        "name": "survival",
        "mc_edition": "java",
        "mc_version": "1.21.1",
        "server_type": "vanilla",
        "config": {"motd": "hi"},
    }


def _search_result() -> CatalogSearchResponse:
    return CatalogSearchResponse(
        hits=[
            CatalogSearchResult(
                project_id="proj-1",
                slug="test-plugin",
                title="Test Plugin",
                description="A test plugin",
                author="author",
                icon_url=None,
                downloads=100,
                categories=["utility"],
                latest_game_versions=["1.21.1"],
            )
        ],
        total_hits=1,
        offset=0,
        limit=20,
    )


def _project_detail() -> tuple[CatalogProject, list[CatalogVersion]]:
    project = CatalogProject(
        project_id="proj-1",
        slug="test-plugin",
        title="Test Plugin",
        description="A test plugin",
        body="Full description",
        author="author",
        icon_url=None,
        downloads=100,
        categories=["utility"],
        game_versions=["1.21.1"],
        loaders=["paper"],
    )
    versions = [
        CatalogVersion(
            version_id="ver-1",
            version_number="1.0.0",
            name="Release 1.0.0",
            game_versions=["1.21.1"],
            loaders=["paper"],
            files=[],
            date_published="2026-01-01T00:00:00Z",
        )
    ]
    return project, versions


def _plugin() -> ServerPlugin:
    return ServerPlugin(
        id=PluginId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        rel_path="plugins/test.jar",
        filename="test.jar",
        display_name="Test Plugin",
        description="A test plugin",
        loader_type=LoaderType.PLUGIN,
        source=PluginSource.MODRINTH,
        source_project_id="proj-1",
        source_version_id="ver-1",
        version_number="1.0.0",
        checksum_sha512="abc123",
        sha256="def456",
        size_bytes=1024,
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


# --- two-layer gate --------------------------------------------------------


def test_non_member_gets_404_on_search() -> None:
    app = _app(member=False, allow=True, search=_FakeUseCase(result=_search_result()))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/search"), params={"q": "test"})
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_install() -> None:
    app = _app(member=True, allow=False, install=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 403


# --- search ----------------------------------------------------------------


def test_search_returns_200() -> None:
    app = _app(member=True, allow=True, search=_FakeUseCase(result=_search_result()))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/search"), params={"q": "test"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_hits"] == 1
    assert body["hits"][0]["slug"] == "test-plugin"


def test_search_unsupported_type_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        search=_FakeUseCase(error=UnsupportedPluginServerTypeError("vanilla")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/search"), params={"q": "test"})
    assert resp.status_code == 422
    assert resp.json()["reason"] == "unsupported_server_type"


def test_search_catalog_upstream_failure_is_502() -> None:
    app = _app(
        member=True,
        allow=True,
        search=_FakeUseCase(error=CatalogUpstreamFailedError("down")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/search"), params={"q": "test"})
    assert resp.status_code == 502
    assert resp.json()["reason"] == "catalog_upstream_failed"


def test_search_answered_404_by_modrinth_is_502(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A query that matches nothing answers 200 with no hits, so a 404 from
    Modrinth's search endpoint is an upstream failure (issue #5086)."""

    server = Server(
        id=ServerId.new(),
        community_id=ServerCommunityId(uuid.uuid4()),
        name=ServerName("fabric"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.FABRIC,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    sent: list[str] = []

    def _upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        return httpx2.Response(404)

    app = _app(member=True, allow=True)
    _shared_app.dependency_overrides[get_search_catalog] = lambda: SearchCatalog(
        uow=uow, catalog=get_catalog_provider()
    )
    client = _client(app)
    real_init = httpx2.AsyncClient.__init__

    def _mock_init(self: httpx2.AsyncClient, **kwargs: Any) -> None:
        real_init(self, transport=httpx2.MockTransport(_upstream), **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", _mock_init)

    resp = client.get(
        _url(server.community_id.value, server.id.value, "/search"),
        params={"q": "test"},
    )

    assert sent == ["/v2/search"]
    assert resp.status_code == 502
    assert resp.json()["reason"] == "catalog_upstream_failed"


def test_gateway_and_dependency_catalog_reasons_differ() -> None:
    """The two catalog failures stay tellable apart from the reason (issue #2406).

    Both surfaces are driven on one app so the assertion reads *both* live
    reasons: it fails whichever side is later renamed onto the other. The 502 is
    the gateway case (Modrinth/GeyserMC answered us badly, RFC 9110 15.6.3); the
    503 is our own version catalog exhausted after its retry budget.
    """

    app = _app(
        member=True,
        allow=True,
        search=_FakeUseCase(error=CatalogUpstreamFailedError("down")),
        create=_FakeUseCase(error=VersionCatalogUnavailableError("source down")),
    )
    client = _client(app)

    gateway = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/search"), params={"q": "test"}
    )
    dependency = client.post(
        f"/api/communities/{uuid.uuid4()}/servers", json=_create_body()
    )

    assert gateway.status_code == 502
    assert dependency.status_code == 503
    assert gateway.json()["reason"] != dependency.json()["reason"]


# --- get project -----------------------------------------------------------


def test_get_project_returns_200() -> None:
    app = _app(
        member=True,
        allow=True,
        get_project=_FakeUseCase(result=_project_detail()),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/projects/test-plugin"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["project"]["slug"] == "test-plugin"
    assert len(body["versions"]) == 1


def test_get_project_not_found_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        get_project=_FakeUseCase(error=CatalogProjectNotFoundError("x")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/projects/nonexistent"),
    )
    assert resp.status_code == 404
    assert resp.json()["reason"] == "catalog_project_not_found"


def test_get_project_with_a_project_less_dependency_returns_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Modrinth dependency named only by ``file_name`` is left out (issue #4737).

    Modrinth lets a modpack name an external file with ``project_id: null``. The
    real use case and adapter answer through the route with the upstream faked.
    """

    server = Server(
        id=ServerId.new(),
        community_id=ServerCommunityId(uuid.uuid4()),
        name=ServerName("fabric"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.FABRIC,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    project = {"id": "1KVo5zza", "slug": "fabulously-optimized", "title": "FO"}
    version = {
        "id": "ver-1",
        "version_number": "6.4.0",
        "files": [],
        "dependencies": [
            {
                "version_id": None,
                "project_id": None,
                "file_name": "Mod Menu Helper.zip",
                "dependency_type": "embedded",
            },
            {
                "version_id": None,
                "project_id": "P7dR8mSH",
                "file_name": None,
                "dependency_type": "required",
            },
        ],
    }

    def _upstream(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/version"):
            return httpx2.Response(200, json=[version])
        return httpx2.Response(200, json=project)

    app = _app(member=True, allow=True)
    _shared_app.dependency_overrides[get_get_catalog_project] = lambda: (
        GetCatalogProject(uow=uow, catalog=ModrinthCatalog())
    )
    client = _client(app)
    real_init = httpx2.AsyncClient.__init__

    def _mock_init(self: httpx2.AsyncClient, **kwargs: Any) -> None:
        real_init(self, transport=httpx2.MockTransport(_upstream), **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", _mock_init)

    resp = client.get(
        _url(server.community_id.value, server.id.value, "/projects/1KVo5zza")
    )

    assert resp.status_code == 200
    assert resp.json()["versions"][0]["dependencies"] == [
        {
            "version_id": None,
            "project_id": "P7dR8mSH",
            "dependency_type": "required",
        }
    ]


@pytest.mark.parametrize(
    ("method", "suffix", "body"),
    [
        ("GET", f"/search?q={'a' * 257}", None),
        ("GET", f"/projects/{'a' * 65}", None),
        ("POST", "/install", {"project_id": "a" * 65, "version_id": "v"}),
    ],
    ids=["search-query", "project-id", "install-project-id"],
)
def test_a_query_or_project_id_over_its_cap_is_422_before_modrinth_is_asked(
    method: str, suffix: str, body: dict[str, str] | None
) -> None:
    """A long enough value made the outbound URL too long for the HTTP client,
    which answered 500 (issue #5089)."""

    search = _FakeUseCase(result=_search_result())
    get_project = _FakeUseCase(result=_project_detail())
    install = _FakeUseCase(result=_plugin())
    client = _client(
        _app(
            member=True,
            allow=True,
            search=search,
            get_project=get_project,
            install=install,
        )
    )

    resp = client.request(method, _url(uuid.uuid4(), uuid.uuid4(), suffix), json=body)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert search.calls == get_project.calls == install.calls == []


# --- install from catalog --------------------------------------------------


def test_install_from_catalog_returns_201() -> None:
    p = _plugin()
    app = _app(member=True, allow=True, install=_FakeUseCase(result=p))
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 201
    assert resp.json()["filename"] == "test.jar"


def test_install_from_catalog_unsettled_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerAssignedError, "server_assigned"),
        (ServerPartlyDeletedError, "deletion_incomplete"),
    ],
)
def test_install_from_catalog_on_a_held_or_partly_deleted_server_is_409(
    error: type[Exception], reason: str
) -> None:
    # At rest, but the stop still holds its Worker for the final snapshot, which
    # would publish over the install (issue #3998); or its delete got past its
    # prune (issue #4813). Both are audited as refusals (issue #5031).
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=error("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_INSTALL]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_install_from_catalog_that_lost_the_lifecycle_lock_is_audited() -> None:
    # The lock was lost before the write it guards (issue #3927), as a busy lock
    # is refused before it: both are audited.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=LifecycleLockLostError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_INSTALL]
    assert recorder.events[0].outcome is Outcome.ERROR


def test_install_from_catalog_bedrock_window_exhausted_is_503() -> None:
    # A Geyser install that found no free Bedrock UDP port (issue #1541).
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=PortRangeExhaustedError("19132-19231")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "geyser", "version_id": "ver-1"},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "bedrock_port_range_exhausted"


def test_install_from_catalog_cache_outage_is_503() -> None:
    # Resolving the jar reaches the content-addressed cache before the plugin row
    # is committed (issue #3233), so the retry starts clean.
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=PluginCacheStorageUnavailableError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "geyser", "version_id": "ver-1"},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_install_from_catalog_bedrock_port_race_is_409() -> None:
    # The UNIQUE(bedrock_port) backstop on a concurrent allocation, translated
    # by the adapter to the typed domain error (issue #1541).
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=PortAlreadyTakenError("uq_server_bedrock_port")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "geyser", "version_id": "ver-1"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "bedrock_port_taken"


def test_install_from_catalog_upstream_failure_is_502() -> None:
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=CatalogUpstreamFailedError("down")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 502
    assert resp.json()["reason"] == "catalog_upstream_failed"


# A catalog file name the upload rule still refuses once sanitised keeps its own
# reason (issue #3957), and a path the store refuses keeps the store's (#4001).
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(InvalidFilePathError("x"), "invalid_path", id="path"),
        pytest.param(
            InvalidFilePathError("x", reason="name_too_long"),
            "name_too_long",
            id="store-refusal",
        ),
        pytest.param(
            InvalidFilePathError("x", reason="invalid_filename"),
            "invalid_filename",
            id="filename",
        ),
    ],
)
def test_install_from_catalog_refused_path_is_422(
    error: InvalidFilePathError, reason: str
) -> None:
    app = _app(member=True, allow=True, install=_FakeUseCase(error=error))
    resp = _client(app).post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == reason


def test_install_from_catalog_checksum_mismatch_is_502() -> None:
    app = _app(
        member=True,
        allow=True,
        install=_FakeUseCase(error=CatalogChecksumMismatchError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/install"),
        json={"project_id": "proj-1", "version_id": "ver-1"},
    )
    assert resp.status_code == 502
    assert resp.json()["reason"] == "checksum_mismatch"
