"""A failed upstream leaves its cause in the API log.

A start without a JAR, a create that cannot read the version list and a Modrinth
call that fails answer a reason only. Each such request logs one WARNING at the
default level, naming the request's path, and with it the server, and the
cause. The real routes, use cases and adapters run here; only the network is
an httpx2 ``MockTransport``.
"""

from __future__ import annotations

import datetime as dt
import functools
import logging
import uuid
from collections.abc import Callable
from typing import Any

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
    get_create_server,
    get_current_user,
    get_install_from_catalog,
    get_membership_visibility,
    get_permission_checker,
    get_search_catalog,
    get_start_server,
)
from mc_server_dashboard_api.servers.adapters.jar_provisioner import (
    CatalogJarProvisioner,
)
from mc_server_dashboard_api.servers.adapters.modrinth_catalog import ModrinthCatalog
from mc_server_dashboard_api.servers.adapters.version_validator import (
    CatalogVersionValidator,
)
from mc_server_dashboard_api.servers.application.catalog import (
    InstallFromCatalog,
    SearchCatalog,
)
from mc_server_dashboard_api.servers.application.lifecycle import StartServer
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServersCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.versions.adapters import ssrf_guard
from mc_server_dashboard_api.versions.adapters.composite import CompositeCatalog
from mc_server_dashboard_api.versions.adapters.http_fetcher import HttpxJsonFetcher
from mc_server_dashboard_api.versions.adapters.http_jar_fetcher import (
    HttpxJarFetcher,
)
from mc_server_dashboard_api.versions.adapters.retry_cache import RetryCachingFetcher
from mc_server_dashboard_api.versions.adapters.vanilla import VanillaCatalog
from mc_server_dashboard_api.versions.application.ensure_jar import EnsureJar
from mc_server_dashboard_api.versions.domain.value_objects import (
    ServerType as CatalogServerType,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakePluginCacheStore,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)
from tests.versions.fakes import FakeJarPool

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_SECRET = "SIGNATURE-0123456789"
_SHA512 = "0" * 128

_VERSION = {
    "id": "ver-1",
    "project_id": "proj-1",
    "version_number": "1",
    "name": "v",
    "game_versions": ["1.21.1"],
    "loaders": ["fabric"],
    "date_published": "2026-01-01T00:00:00Z",
    "dependencies": [],
    "files": [
        {
            "url": "https://github.com/o/r/releases/download/v1/x.jar",
            "filename": "x.jar",
            "primary": True,
            "size": 5,
            "hashes": {"sha512": _SHA512, "sha1": "0" * 40},
        }
    ],
}
_PROJECT = {"id": "proj-1", "slug": "p", "title": "P", "team": "t"}


class _Member(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return True


class _Allow(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return True


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(
        "[Errno -3] Temporary failure in name resolution", request=request
    )


def _modrinth(download: Callable[[httpx2.Request], httpx2.Response]) -> Any:
    """Modrinth answers the install's lookups; ``download`` answers the jar."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/version"):
            return httpx2.Response(200, json=[_VERSION])
        if path.startswith("/v2/project/"):
            return httpx2.Response(200, json=_PROJECT)
        if path.startswith("/v2/team/"):
            return httpx2.Response(200, json=[])
        return download(request)

    return handler


def _times_out(request: httpx2.Request) -> httpx2.Response:
    # A read that times out carries no message.
    raise httpx2.ReadTimeout("", request=request)


def _wrong_bytes(_: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, content=b"12345")


def _signed_then_refused(request: httpx2.Request) -> httpx2.Response:
    # The release download redirects to a signed URL, which then refuses.
    if request.url.path == "/asset":
        return httpx2.Response(403)
    return httpx2.Response(
        302,
        headers={
            "location": "https://objects.githubusercontent.com/asset"
            f"?X-Amz-Signature={_SECRET}"
        },
    )


def _server(server_type: ServerType, mc_version: str) -> Server:
    return Server(
        id=ServerId(uuid.uuid4()),
        community_id=ServersCommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version=mc_version,
        server_type=server_type,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _version_list() -> CompositeCatalog:
    fetcher = RetryCachingFetcher(inner=HttpxJsonFetcher())
    return CompositeCatalog(
        by_type={CatalogServerType.VANILLA: VanillaCatalog(fetcher=fetcher)}
    )


def _start(app: FastAPI, server: Server, uow: FakeUnitOfWork) -> None:
    ensure_jar = EnsureJar(
        catalog=_version_list(), fetcher=HttpxJarFetcher(), pool=FakeJarPool()
    )
    use_case = StartServer(
        uow=uow,
        control_plane=FakeControlPlane(place_to=WorkerId(uuid.uuid4())),
        clock=FakeClock(_NOW),
        jar_provisioner=CatalogJarProvisioner(ensure_jar=ensure_jar),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )
    app.dependency_overrides[get_start_server] = lambda: use_case


def _create(app: FastAPI, server: Server, uow: FakeUnitOfWork) -> None:
    use_case = CreateServer(
        uow=uow,
        clock=FakeClock(_NOW),
        version_validator=CatalogVersionValidator(catalog=_version_list()),
        file_store=FakeFileStore(),
        port_range=PortRange(start=25565, end=25600),
    )
    app.dependency_overrides[get_create_server] = lambda: use_case


def _search(app: FastAPI, server: Server, uow: FakeUnitOfWork) -> None:
    use_case = SearchCatalog(uow=uow, catalog=ModrinthCatalog())
    app.dependency_overrides[get_search_catalog] = lambda: use_case


def _install(app: FastAPI, server: Server, uow: FakeUnitOfWork) -> None:
    use_case = InstallFromCatalog(
        uow=uow,
        catalog=ModrinthCatalog(),
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )
    app.dependency_overrides[get_install_from_catalog] = lambda: use_case


_INSTALL_BODY = {"project_id": "proj-1", "version_id": "ver-1"}


@pytest.mark.parametrize(
    ("wire", "server_type", "network", "method", "suffix", "body", "answer", "cause"),
    [
        pytest.param(
            _start,
            ServerType.VANILLA,
            _unreachable,
            "POST",
            "/start",
            None,
            (503, "jar_unavailable"),
            "Temporary failure in name resolution (ConnectError)",
            id="start, version list unreachable",
        ),
        pytest.param(
            _create,
            ServerType.VANILLA,
            _unreachable,
            "POST",
            None,
            {
                "name": "survival",
                "mc_edition": "java",
                "mc_version": "1.21.1",
                "server_type": "vanilla",
            },
            (503, "catalog_unavailable"),
            "vanilla 1.21.1: [Errno -3] Temporary failure in name resolution "
            "(ConnectError)",
            id="create, version list unreachable",
        ),
        pytest.param(
            _search,
            ServerType.FABRIC,
            _unreachable,
            "GET",
            "/catalog/search",
            None,
            (502, "catalog_upstream_failed"),
            "Temporary failure in name resolution (ConnectError)",
            id="search, Modrinth unreachable",
        ),
        pytest.param(
            _install,
            ServerType.FABRIC,
            _unreachable,
            "POST",
            "/catalog/install",
            _INSTALL_BODY,
            (502, "catalog_upstream_failed"),
            "Temporary failure in name resolution (ConnectError)",
            id="install, Modrinth unreachable",
        ),
        pytest.param(
            _install,
            ServerType.FABRIC,
            _modrinth(_times_out),
            "POST",
            "/catalog/install",
            _INSTALL_BODY,
            (502, "catalog_upstream_failed"),
            ": ReadTimeout",
            id="install, jar download times out",
        ),
        pytest.param(
            _install,
            ServerType.FABRIC,
            _modrinth(_wrong_bytes),
            "POST",
            "/catalog/install",
            _INSTALL_BODY,
            (502, "checksum_mismatch"),
            f"expected {_SHA512}, got ",
            id="install, jar checksum differs",
        ),
        pytest.param(
            _install,
            ServerType.FABRIC,
            _modrinth(_signed_then_refused),
            "POST",
            "/catalog/install",
            _INSTALL_BODY,
            (502, "catalog_upstream_failed"),
            "Client error '403 Forbidden' for url 'https://93.184.216.34/asset' "
            "(HTTPStatusError)",
            id="install, signed jar download refused",
        ),
    ],
)
def test_a_failed_upstream_logs_one_warning_with_its_cause(
    shared_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    wire: Callable[[FastAPI, Server, FakeUnitOfWork], None],
    server_type: ServerType,
    network: Callable[[httpx2.Request], httpx2.Response],
    method: str,
    suffix: str | None,
    body: dict[str, object] | None,
    answer: tuple[int, str],
    cause: str,
) -> None:
    transport = httpx2.MockTransport(network)
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        functools.partial(httpx2.AsyncClient, transport=transport),
    )

    async def _public(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public)
    server = _server(server_type, "1.21.1")
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    shared_app.dependency_overrides[get_current_user] = lambda: make_user()
    shared_app.dependency_overrides[get_membership_visibility] = lambda: _Member()
    shared_app.dependency_overrides[get_permission_checker] = lambda: _Allow()
    wire(shared_app, server, uow)
    path = f"/api/communities/{server.community_id.value}/servers"
    if suffix is not None:
        path += f"/{server.id.value}{suffix}"
    caplog.set_level(logging.INFO)

    resp = enter_client(TestClient(shared_app)).request(
        method, path, params={"q": "a"} if method == "GET" else None, json=body
    )

    assert (resp.status_code, resp.json()["reason"]) == answer
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    line = warnings[0].getMessage()
    assert f"{method} {path}" in line
    assert f"answered {answer[0]} {answer[1]}" in line
    assert cause in line
    assert _SECRET not in line
