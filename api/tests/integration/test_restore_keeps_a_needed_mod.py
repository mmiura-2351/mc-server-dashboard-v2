"""A restore keeps a mod the backup holds when its jar declares itself client-only.

A Fabric jar whose manifest says ``"environment": "client"`` is not loaded on a server,
but Fabric Loader does not start a server whose mod depends on it while the jar is
absent. Resolve installs such a dependency as ``both``, and a user can set ``both`` by
hand. A backup then holds the jar in ``mods/``. After the row changes, by an uninstall,
an update or otherwise, a restore of that backup must put the jar back where the server
finds it, so the dependency checklist stays clear.

Drives the real app on the real database, over the object backend on an in-memory S3,
so the plugin cache is the real one: with no cache the restore never takes a jar out.
Modrinth and the version catalog are faked.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import uuid
import zipfile
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.dependencies import (
    get_catalog_provider,
    get_current_user,
    get_version_catalog,
)
from mc_server_dashboard_api.identity.adapters.unit_of_work import SqlAlchemyUnitOfWork
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogDependency,
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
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


def _fabric_jar(
    mod_id: str, version: str, *, environment: str = "*", depends: dict[str, str]
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        manifest = {
            "schemaVersion": 1,
            "id": mod_id,
            "version": version,
            "environment": environment,
            "depends": depends,
        }
        zf.writestr("fabric.mod.json", json.dumps(manifest))
    return buf.getvalue()


# ``app`` runs on the server and needs ``lib``, whose jar says it is for clients only.
_APP = _fabric_jar("app", "1.0.0", depends={"lib": "*"})
_LIB = {
    version: _fabric_jar("lib", f"{version}.0.0", environment="client", depends={})
    for version in ("1", "2")
}


def _catalog(lib_files: dict[str, str]) -> FakeCatalogProvider:
    """Modrinth with ``app``, which needs ``lib``, and ``lib`` in two versions.

    ``lib_files`` names each version's file. Modrinth marks ``lib`` unsupported on
    servers, as its jar does.
    """

    catalog = FakeCatalogProvider()

    def seed(
        project_id: str,
        versions: list[tuple[str, str, bytes]],
        *,
        server_side: str,
        dependencies: list[CatalogDependency],
    ) -> None:
        seeded = []
        for version_id, filename, data in versions:
            url = f"https://cdn.modrinth.com/data/{project_id}/versions/{version_id}/{filename}"
            catalog.seed_file(url, data)
            seeded.append(
                CatalogVersion(
                    version_id=version_id,
                    version_number=version_id,
                    name=version_id,
                    game_versions=["1.21.1"],
                    loaders=["fabric"],
                    files=[
                        CatalogFile(
                            url=url,
                            filename=filename,
                            size=len(data),
                            sha512=hashlib.sha512(data).hexdigest(),
                            primary=True,
                        )
                    ],
                    date_published="2026-12-01T00:00:00Z",
                    dependencies=dependencies,
                )
            )
        catalog.seed_project(
            CatalogProject(
                project_id=project_id,
                slug=f"{project_id}-slug",
                title=project_id,
                description="",
                body="",
                author=None,
                icon_url=None,
                downloads=0,
                categories=[],
                game_versions=["1.21.1"],
                loaders=["fabric"],
                client_side="required",
                server_side=server_side,
            ),
            seeded,
        )

    seed(
        "lib",
        [(f"lib{v}", lib_files[v], _LIB[v]) for v in ("2", "1")],
        server_side="unsupported",
        dependencies=[],
    )
    seed(
        "app",
        [("app1", "app-1.jar", _APP)],
        server_side="required",
        dependencies=[
            CatalogDependency(
                version_id=None, project_id="lib", dependency_type="required"
            )
        ],
    )
    return catalog


class _OneVersionCatalog(VersionCatalog):
    """A catalog that offers every type at ``1.21.1`` and resolves nothing."""

    async def list_versions(self, server_type: ServerType) -> list[VersionRef]:
        return [VersionRef(server_type=server_type, version="1.21.1")]

    async def resolve(self, server_type: ServerType, version: str) -> JarSource:
        raise NotImplementedError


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
        yield admin
    finally:
        # An early migration's downgrade refuses a Fabric server.
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM server"))
        await engine.dispose()
        await downgrade_base(_DB_URL)


class _Server:
    """The admin's client and one Fabric server, over the app with ``catalog``."""

    def __init__(self, admin: User, catalog: FakeCatalogProvider) -> None:
        app = create_app()
        app.dependency_overrides[get_current_user] = lambda: admin
        app.dependency_overrides[get_version_catalog] = _OneVersionCatalog
        app.dependency_overrides[get_catalog_provider] = lambda: catalog
        self.client = enter_client(TestClient(app, raise_server_exceptions=False))
        owner = {"name": "c", "owner_user_id": str(admin.id.value)}
        community = _ok(self.client.post("/api/communities", json=owner))["id"]
        body = {
            "name": f"s{uuid.uuid4().hex[:10]}",
            "mc_edition": "java",
            "mc_version": "1.21.1",
            "server_type": "fabric",
            "config": {},
        }
        server = _ok(
            self.client.post(f"/api/communities/{community}/servers", json=body)
        )
        self.path = f"/api/communities/{community}/servers/{server['id']}"

    def post(self, path: str, **kwargs: Any) -> Any:
        return _ok(self.client.post(f"{self.path}{path}", **kwargs))

    def get(self, path: str) -> Any:
        return _ok(self.client.get(f"{self.path}{path}"))

    def row(self, mod_identifier: str) -> dict[str, Any]:
        rows = self.get("/plugins")["plugins"]
        [row] = [r for r in rows if r["mod_identifier"] == mod_identifier]
        return dict(row)

    def backup(self) -> str:
        return str(self.post("/backups")["id"])

    def restore(self, backup: str) -> None:
        self.post(f"/backups/{backup}/restore")

    def mods(self) -> list[str]:
        listing = self.get("/files?path=mods&list=true")
        return sorted(entry["name"] for entry in listing["entries"])

    def findings(self) -> dict[str, Any]:
        """What the dependency checklist reports, less its empty lists."""

        return {k: v for k, v in self.get("/plugins/validate").items() if v}


def _ok(response: Any) -> Any:
    assert response.status_code in (200, 201, 204), response.text
    return response.json() if response.content else None


def test_a_restore_after_an_uninstall_keeps_the_jar(_admin: User) -> None:
    server = _Server(_admin, _catalog({"1": "lib-1.jar", "2": "lib-2.jar"}))
    server.post("/catalog/install", json={"project_id": "app", "version_id": "app1"})
    server.post("/plugins/resolve/apply", json={})
    lib = server.row("lib")
    assert (lib["side"], server.mods()) == ("both", ["app-1.jar", lib["filename"]])
    backup = server.backup()
    _ok(server.client.delete(f"{server.path}/plugins/{lib['id']}"))

    server.restore(backup)

    assert server.mods() == ["app-1.jar", lib["filename"]]
    assert server.findings() == {}


@pytest.mark.parametrize(
    "lib_files",
    [
        pytest.param({"1": "lib-1.jar", "2": "lib-2.jar"}, id="new-file-name"),
        pytest.param({"1": "lib.jar", "2": "lib.jar"}, id="same-file-name"),
    ],
)
def test_a_restore_after_an_update_keeps_the_jar(
    _admin: User, lib_files: dict[str, str]
) -> None:
    server = _Server(_admin, _catalog(lib_files))
    server.post("/catalog/install", json={"project_id": "app", "version_id": "app1"})
    server.post("/plugins/resolve/apply", json={})
    lib = server.row("lib")
    assert lib["side"] == "both"
    backup = server.backup()
    other = "lib1" if lib["version_number"] == "lib2" else "lib2"
    server.post(f"/plugins/{lib['id']}/update", json={"version_id": other})

    server.restore(backup)

    assert server.mods() == ["app-1.jar", lib["filename"]]
    assert server.findings() == {}


def test_a_restore_after_a_side_set_by_hand_keeps_the_jar(_admin: User) -> None:
    server = _Server(_admin, _catalog({"1": "lib-1.jar", "2": "lib-2.jar"}))
    for name, data in (("app.jar", _APP), ("lib.jar", _LIB["1"])):
        server.post(
            "/plugins", files={"file": (name, data)}, data={"display_name": name}
        )
    lib = server.row("lib")
    assert (lib["side"], server.mods()) == ("client", ["app.jar"])
    server.post(f"/plugins/{lib['id']}/side", json={"side": "both"})
    backup = server.backup()
    _ok(server.client.delete(f"{server.path}/plugins/{lib['id']}"))

    server.restore(backup)

    assert server.mods() == ["app.jar", "lib.jar"]
    assert server.findings() == {}
