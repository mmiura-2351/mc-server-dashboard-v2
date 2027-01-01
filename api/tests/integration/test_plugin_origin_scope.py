"""A restore or a folder import takes a jar's catalog origin from its own community.

A jar that a backup restore or a folder import finds with no plugin row takes its
source, project and version from a catalog row with the same SHA-512, and a catalog row
whose jar a restore puts back with other bytes takes its version from a row of its
project. Both read only the rows of the community's own servers: another community's
rows, whether an import claimed them or a catalog install wrote them, neither steer the
answer nor show through it.

Drives the real app on the real database, over the object backend on an in-memory S3,
so the plugin cache is the real one. Modrinth and the version catalog are faked.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import os
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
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
from mc_server_dashboard_api.servers.application.export_import import (
    EXPORT_FORMAT_VERSION,
    EXPORT_METADATA_FILENAME,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.plugin import PluginId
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


def _jar(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.yml", f"name: {name}\nversion: 1\nmain: x.{name}\n")
    return buf.getvalue()


# A jar two catalog projects publish, and that anyone may also hold by hand.
_SHARED = _jar("Shared")
_GOOD_1 = _jar("GoodOne")
_GOOD_2 = _jar("GoodTwo")

# What a jar with no known catalog origin gets.
_UNKNOWN = ("unknown", None, None, None)


def _catalog() -> FakeCatalogProvider:
    catalog = FakeCatalogProvider()

    def seed(project_id: str, versions: list[tuple[str, str, str, bytes]]) -> None:
        seeded = []
        for version_id, number, filename, data in versions:
            url = f"https://cdn.modrinth.com/data/{project_id}/versions/{version_id}/{filename}"
            catalog.seed_file(url, data)
            seeded.append(
                CatalogVersion(
                    version_id=version_id,
                    version_number=number,
                    name=version_id,
                    game_versions=["1.21.1"],
                    loaders=["paper"],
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
                loaders=["paper"],
            ),
            seeded,
        )

    seed("sharedproj", [("shared1", "1.0", "shared.jar", _SHARED)])
    seed("otherproj", [("other1", "7.0", "other.jar", _SHARED)])
    seed(
        "goodproj",
        [
            ("good2", "2.0", "good.jar", _GOOD_2),
            ("good1", "1.0", "good.jar", _GOOD_1),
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
    finally:
        await engine.dispose()
    try:
        yield admin
    finally:
        await downgrade_base(_DB_URL)


@dataclass(frozen=True)
class _World:
    """The admin's client, and the paths of two communities the admin owns."""

    client: TestClient
    a: str
    b: str


@pytest.fixture
def world(_admin: User) -> _World:
    app = create_app()
    catalog = _catalog()
    app.dependency_overrides[get_current_user] = lambda: _admin
    app.dependency_overrides[get_version_catalog] = _OneVersionCatalog
    app.dependency_overrides[get_catalog_provider] = lambda: catalog
    client = enter_client(TestClient(app, raise_server_exceptions=False))

    def community(name: str) -> str:
        body = {"name": name, "owner_user_id": str(_admin.id.value)}
        return (
            f"/api/communities/{_ok(client.post('/api/communities', json=body))['id']}"
        )

    return _World(client=client, a=community("a"), b=community("b"))


@pytest.fixture
def _ids_in_creation_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plugin ids that sort in the order the rows are made.

    Among rows that match equally, a lookup ordered by id then meets the oldest first.
    """

    counter = itertools.count(1)
    monkeypatch.setattr(
        PluginId, "new", classmethod(lambda cls: cls(uuid.UUID(int=next(counter))))
    )


def _ok(response: Any) -> Any:
    assert response.status_code in (200, 201, 204), response.text
    return response.json() if response.content else None


def _origin(row: dict[str, Any]) -> tuple[str, str | None, str | None, str | None]:
    return (
        row["source"],
        row["source_project_id"],
        row["source_version_id"],
        row["version_number"],
    )


def _server(client: TestClient, community: str) -> str:
    body = {
        "name": f"s{uuid.uuid4().hex[:10]}",
        "mc_edition": "java",
        "mc_version": "1.21.1",
        "server_type": "paper",
        "config": {},
    }
    server = _ok(client.post(f"{community}/servers", json=body))
    return f"{community}/servers/{server['id']}"


def _only_row(client: TestClient, server: str) -> dict[str, Any]:
    [row] = _ok(client.get(f"{server}/plugins"))["plugins"]
    return cast(dict[str, Any], row)


def _install(client: TestClient, server: str, project: str, version: str) -> str:
    body = {"project_id": project, "version_id": version}
    return str(_ok(client.post(f"{server}/catalog/install", json=body))["id"])


def _upload(client: TestClient, server: str, name: str, data: bytes) -> str:
    response = client.post(
        f"{server}/plugins", files={"file": (name, data)}, data={"display_name": name}
    )
    return str(_ok(response)["id"])


def _restored(
    client: TestClient, community: str, put: Callable[[str], str]
) -> dict[str, Any]:
    """The row a restore gives a jar that ``put`` added and that was removed since."""

    server = _server(client, community)
    plugin = put(server)
    backup = _ok(client.post(f"{server}/backups"))["id"]
    _ok(client.delete(f"{server}/plugins/{plugin}"))
    _ok(client.post(f"{server}/backups/{backup}/restore"))
    return _only_row(client, server)


def _folder_imported(
    client: TestClient, community: str, name: str, data: bytes
) -> dict[str, Any]:
    """The row a folder import gives the jar ``name``."""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("server.properties", "motd=x\n")
        zf.writestr(f"plugins/{name}", data)
    response = client.post(
        f"{community}/servers/import",
        files={"file": ("folder.zip", buf.getvalue())},
        data={
            "name": f"f{uuid.uuid4().hex[:10]}",
            "server_type": "paper",
            "mc_version": "1.21.1",
        },
    )
    return _only_row(client, f"{community}/servers/{_ok(response)['id']}")


def _by_hand(client: TestClient, community: str) -> dict[str, dict[str, Any]]:
    """The rows a restore and a folder import give the shared jar held by hand."""

    return {
        "restore": _restored(
            client,
            community,
            lambda server: _upload(client, server, "shared.jar", _SHARED),
        ),
        "folder import": _folder_imported(client, community, "shared.jar", _SHARED),
    }


def _import_claiming(
    client: TestClient, community: str, claims: dict[str, tuple[bytes, dict[str, str]]]
) -> None:
    """Import an export whose plugin entries claim catalog fields for their jars.

    ``claims`` maps a jar's file name to its bytes, which the archive holds, and to the
    catalog fields its entry states.
    """

    metadata = {
        "format": EXPORT_FORMAT_VERSION,
        "name": "exported",
        "mc_edition": "java",
        "mc_version": "1.21.1",
        "server_type": "paper",
        "exported_at": "2026-12-01T00:00:00+00:00",
        "plugins": [
            {
                "rel_path": f"plugins/{name}",
                "filename": name,
                "display_name": name,
                "loader_type": "plugin",
                **fields,
            }
            for name, (_, fields) in claims.items()
        ],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(EXPORT_METADATA_FILENAME, json.dumps(metadata))
        zf.writestr("server.properties", "motd=x\n")
        for name, (data, _) in claims.items():
            zf.writestr(f"plugins/{name}", data)
    response = client.post(
        f"{community}/servers/import",
        files={"file": ("export.zip", buf.getvalue())},
        data={"name": f"i{uuid.uuid4().hex[:10]}"},
    )
    _ok(response)


def test_an_import_in_one_community_names_no_project_or_version_in_another(
    world: _World,
) -> None:
    client = world.client
    _import_claiming(
        client,
        world.a,
        {
            "shared.jar": (
                _SHARED,
                {
                    "source": "modrinth",
                    "source_project_id": "claimedproj",
                    "source_version_id": "claimed1",
                    "version_number": "9.0",
                },
            ),
            # goodproj's own project, with its newer version's id for the older jar.
            "good.jar": (
                _GOOD_1,
                {
                    "source": "modrinth",
                    "source_project_id": "goodproj",
                    "source_version_id": "good2",
                    "version_number": "2.0",
                },
            ),
        },
    )

    rows = _by_hand(client, world.b)
    # B installs goodproj 1.0, backs up, updates to 2.0, and restores the backup: the
    # row keeps its project, and its jar is 1.0 again under the same file name.
    older = _server(client, world.b)
    plugin = _install(client, older, "goodproj", "good1")
    backup = _ok(client.post(f"{older}/backups"))["id"]
    _ok(client.post(f"{older}/plugins/{plugin}/update", json={"version_id": "good2"}))
    _ok(client.post(f"{older}/backups/{backup}/restore"))
    rows["restore of an older jar"] = _only_row(client, older)

    assert {path: _origin(row) for path, row in rows.items()} == {
        "restore": _UNKNOWN,
        "folder import": _UNKNOWN,
        "restore of an older jar": ("modrinth", "goodproj", None, None),
    }


def test_a_jar_the_community_installed_gets_its_project_back_on_a_restore(
    world: _World, _ids_in_creation_order: None
) -> None:
    client = world.client
    # Another community installed, first, a project that publishes the same jar.
    _install(client, _server(client, world.a), "otherproj", "other1")
    # B installed the jar from the catalog on two servers; on one it is removed, and a
    # restore brings it back.
    _install(client, _server(client, world.b), "sharedproj", "shared1")
    row = _restored(
        client,
        world.b,
        lambda server: _install(client, server, "sharedproj", "shared1"),
    )

    assert _origin(row) == ("modrinth", "sharedproj", "shared1", "1.0")


def test_a_catalog_install_in_one_community_changes_no_origin_in_another(
    world: _World,
) -> None:
    client = world.client
    before = _by_hand(client, world.b)
    # A catalog project that republishes the jar B holds by hand.
    _install(client, _server(client, world.a), "otherproj", "other1")
    after = _by_hand(client, world.b)

    assert {path: _origin(row) for path, row in after.items()} == {
        path: _origin(row) for path, row in before.items()
    }


def test_a_restore_or_folder_import_does_not_tell_what_another_community_installed(
    world: _World,
) -> None:
    client = world.client
    before = _by_hand(client, world.a)
    _install(client, _server(client, world.b), "sharedproj", "shared1")
    after = _by_hand(client, world.a)

    assert {path: _origin(row) for path, row in after.items()} == {
        path: _origin(row) for path, row in before.items()
    }
