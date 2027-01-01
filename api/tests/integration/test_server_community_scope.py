"""A route of one community answers 404 for a server of another.

The route gate checks the caller against the community in the path, not the server the
path names: the use case's read of the server refuses one of another community, as it
refuses an unknown id. Each case asks, as a member of both communities holding every
permission, for one server under the route of the other community and under its own.
Its own answers, so the 404 comes from the community check and not from the route.

Drives the real app on the real database, over the object backend on an in-memory S3.
The version catalog and Modrinth are faked.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.dependencies import (
    get_authenticate_request,
    get_catalog_provider,
    get_current_user,
    get_version_catalog,
)
from mc_server_dashboard_api.identity.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.identity.application.authenticate_request import (
    Authentication,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.versions.domain.catalog import VersionCatalog
from mc_server_dashboard_api.versions.domain.value_objects import (
    JarSource,
    ServerType,
    VersionRef,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.fakes import FakeCatalogProvider
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)


class _OneVersionCatalog(VersionCatalog):
    """A catalog that offers every type at ``1.21.1`` and resolves nothing."""

    async def list_versions(self, server_type: ServerType) -> list[VersionRef]:
        return [VersionRef(server_type=server_type, version="1.21.1")]

    async def resolve(self, server_type: ServerType, version: str) -> JarSource:
        raise NotImplementedError


class _Authenticated:
    """Accepts any Bearer token as ``user``'s: the export download reads no other."""

    def __init__(self, user: User) -> None:
        self._user = user

    async def __call__(self, *, access_token: str) -> Authentication:
        return Authentication(
            user=self._user, expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        )


@pytest.fixture
async def _admin(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[User]:
    """The real test DB at head, holding one platform admin; the object backend."""

    assert _DB_URL is not None
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "object")
    for key, value in {
        "ENDPOINT": "http://s3.invalid",
        "BUCKET": "mcsd",
        "ACCESS_KEY": "ak",
        "SECRET_KEY": "sk",
    }.items():
        monkeypatch.setenv(f"MCD_API_STORAGE__OBJECT__{key}", value)
    backing = FakeS3Store()
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.make_s3_client_factory",
        lambda **_kwargs: fake_s3_factory(backing),
    )
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    admin = make_user(is_platform_admin=True)
    engine = create_async_engine(_DB_URL)
    try:
        async with SqlAlchemyUnitOfWork(create_session_factory(engine)) as uow:
            await uow.users.add(admin)
            await uow.commit()
    finally:
        await engine.dispose()
    try:
        yield admin
    finally:
        await downgrade_base(_DB_URL)


@dataclass(frozen=True)
class _World:
    """The admin's client, the paths of two communities it owns, and a server of B."""

    client: TestClient
    a: str
    b: str
    server: str


@pytest.fixture
def world(_admin: User) -> _World:
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: _admin
    app.dependency_overrides[get_authenticate_request] = lambda: _Authenticated(_admin)
    app.dependency_overrides[get_version_catalog] = _OneVersionCatalog
    app.dependency_overrides[get_catalog_provider] = FakeCatalogProvider
    client = enter_client(
        TestClient(
            app,
            raise_server_exceptions=False,
            headers={"Authorization": "Bearer token"},
        )
    )

    def community(name: str) -> str:
        body = {"name": name, "owner_user_id": str(_admin.id.value)}
        return (
            f"/api/communities/{_ok(client.post('/api/communities', json=body))['id']}"
        )

    a, b = community("a"), community("b")
    body = {
        "name": f"s{uuid.uuid4().hex[:10]}",
        "mc_edition": "java",
        "mc_version": "1.21.1",
        "server_type": "paper",
        "config": {},
    }
    server = _ok(client.post(f"{b}/servers", json=body))["id"]
    return _World(client=client, a=a, b=b, server=server)


def _ok(response: Any) -> Any:
    assert response.status_code in (200, 201), response.text
    return response.json()


# The route that reaches each path with the least else in its way: the method, and the
# route's path after the server's.
_ROUTES = {
    "catalog": ("GET", "/catalog/search"),
    "export": ("GET", "/export"),
    "client modpack": ("GET", "/client-mods"),
    "plugin resolution": ("POST", "/plugins/resolve"),
    "server worker": ("GET", "/worker"),
}


@pytest.mark.parametrize(("method", "route"), list(_ROUTES.values()), ids=list(_ROUTES))
def test_a_route_of_another_community_does_not_find_the_server(
    world: _World, method: str, route: str
) -> None:
    own = world.client.request(method, f"{world.b}/servers/{world.server}{route}")
    other = world.client.request(method, f"{world.a}/servers/{world.server}{route}")

    assert own.status_code == 200, own.text
    assert other.status_code == 404
    assert other.json()["reason"] == "not_found"
