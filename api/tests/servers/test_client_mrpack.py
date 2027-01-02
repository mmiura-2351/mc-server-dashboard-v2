"""The client modpack as a Modrinth modpack, ``.mrpack``.

Each request runs the real :class:`DownloadClientMrpack` over in-memory fakes:
the unit of work, the catalog, the plugin cache and the loader versions. Where
the answer's shape matters, the catalog is the real Modrinth adapter over a mock
transport. No test reaches Modrinth or a version catalog.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
import json
import uuid
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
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
    get_current_user,
    get_download_client_modpack,
    get_download_client_mrpack,
    get_membership_visibility,
    get_permission_checker,
)
from mc_server_dashboard_api.servers.adapters.modrinth_catalog import ModrinthCatalog
from mc_server_dashboard_api.servers.application.backups import RestoreBackup
from mc_server_dashboard_api.servers.application.client_modpack import (
    DownloadClientModpack,
    DownloadClientMrpack,
)
from mc_server_dashboard_api.servers.application.client_modpack_zip import (
    stream_client_modpack,
)
from mc_server_dashboard_api.servers.application.mrpack import parse_index
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import BackupStorageUnavailableError
from mc_server_dashboard_api.servers.domain.loader_versions import LoaderVersions
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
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
from mc_server_dashboard_api.servers.domain.version_validator import (
    CatalogUnavailableError,
)
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeCatalogProvider,
    FakeClock,
    FakePluginCacheStore,
    FakeUnitOfWork,
)
from tests.servers.test_modrinth_catalog_adapter import _route_to
from tests.store_ownership import FakeStoreOwnership

_NOW = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC)
_MEDIA_TYPE = "application/x-modrinth-modpack+zip"
_LOADER_VERSIONS = {ServerType.FABRIC: "0.16.9", ServerType.FORGE: "47.3.0"}


class _Visibility(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return True


class _Checker(PermissionChecker):
    def __init__(self, *, allow: bool) -> None:
        self._allow = allow

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return self._allow


class _LoaderVersions(LoaderVersions):
    """Answers ``version``, or raises ``error``, and records each call."""

    def __init__(self, version: str, *, error: Exception | None = None) -> None:
        self._version = version
        self._error = error
        self.calls: list[tuple[str, str]] = []

    async def current(self, *, server_type: str, mc_version: str) -> str:
        self.calls.append((server_type, mc_version))
        if self._error is not None:
            raise self._error
        return self._version


@dataclass
class _Env:
    server: Server
    uow: FakeUnitOfWork
    catalog: FakeCatalogProvider
    cache: FakePluginCacheStore
    loader_versions: _LoaderVersions
    use_case: DownloadClientMrpack

    @property
    def url(self) -> str:
        return (
            f"/api/communities/{self.server.community_id.value}"
            f"/servers/{self.server.id.value}/client-mods/mrpack"
        )


def _env(
    server_type: ServerType = ServerType.FABRIC,
    *,
    catalog: FakeCatalogProvider | None = None,
    loader_error: Exception | None = None,
) -> _Env:
    uow = FakeUnitOfWork()
    server = Server(
        id=ServerId.new(),
        community_id=ServersCommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.20.1",
        server_type=server_type,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )
    uow.servers.seed(server)
    catalog = catalog or FakeCatalogProvider()
    cache = FakePluginCacheStore()
    loader_versions = _LoaderVersions(
        _LOADER_VERSIONS.get(server_type, ""), error=loader_error
    )
    use_case = DownloadClientMrpack(
        uow=uow,
        cache=cache,
        catalog=catalog,
        loader_versions=loader_versions,
        clock=FakeClock(_NOW),
    )
    return _Env(server, uow, catalog, cache, loader_versions, use_case)


def _mod(
    env: _Env,
    order: int,
    filename: str,
    content: bytes,
    *,
    side: str,
    cached: bool = True,
    hashed: bool = True,
) -> ServerPlugin:
    """Seed an enabled mod with ``content`` as its jar; listed in ``order``."""

    sha256 = hashlib.sha256(content).hexdigest()
    if cached:
        env.cache.blobs[sha256] = content
    plugin = ServerPlugin(
        id=PluginId.new(),
        server_id=env.server.id,
        rel_path=f"mods/{filename}",
        filename=filename,
        display_name=f"{order:02d} {filename}",
        description=None,
        loader_type=LoaderType.MOD,
        source=PluginSource.LOCAL,
        source_project_id=None,
        source_version_id=None,
        version_number=None,
        checksum_sha512=hashlib.sha512(content).hexdigest() if hashed else None,
        sha256=sha256,
        size_bytes=len(content),
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        side=side,  # type: ignore[arg-type]
    )
    env.uow.plugins.seed(plugin)
    return plugin


def _hosted(env: _Env, content: bytes, *, url: str) -> CatalogFile:
    """Seed a Modrinth project whose version holds ``content`` at ``url``."""

    file = CatalogFile(
        url=url,
        filename=url.rsplit("/", 1)[-1],
        size=len(content),
        sha512=hashlib.sha512(content).hexdigest(),
        primary=True,
        sha1=hashlib.sha1(content).hexdigest(),
    )
    project_id = f"p-{len(env.catalog.projects)}"
    env.catalog.seed_project(
        CatalogProject(
            project_id=project_id,
            slug=f"slug-{project_id}",
            title=project_id,
            description="",
            body="",
            author=None,
            icon_url=None,
            downloads=0,
            categories=[],
            game_versions=["1.20.1"],
            loaders=["fabric"],
        ),
        [
            CatalogVersion(
                version_id=f"{project_id}-v",
                version_number="1.0.0",
                name="1.0.0",
                game_versions=["1.20.1"],
                loaders=["fabric"],
                files=[file],
                date_published="2026-01-01T00:00:00Z",
            )
        ],
    )
    return file


async def _pack(env: _Env) -> zipfile.ZipFile:
    """The pack the use case streams for the env's server."""

    pack = await env.use_case(
        community_id=env.server.community_id, server_id=env.server.id
    )
    archive = b"".join([chunk async for chunk in pack.stream])
    return zipfile.ZipFile(io.BytesIO(archive))


def _index(pack: zipfile.ZipFile) -> dict[str, Any]:
    index: dict[str, Any] = json.loads(pack.read("modrinth.index.json"))
    return index


def _client(env: _Env, *, allow: bool = True) -> TestClient:
    app: FastAPI = _shared_app
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _Visibility()
    app.dependency_overrides[get_permission_checker] = lambda: _Checker(allow=allow)
    app.dependency_overrides[get_download_client_mrpack] = lambda: env.use_case
    return enter_client(TestClient(app))


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


_CDN = "https://cdn.modrinth.com/data/AANobbMI/versions/mc1.20.1-0.5.3"


def test_a_pack_lists_the_mod_modrinth_hosts_and_embeds_the_other() -> None:
    env = _env()
    hosted_jar = b"sodium-bytes"
    own_jar = b"own-client-mod-bytes"
    _mod(env, 1, "sodium.jar", hosted_jar, side="both")
    _mod(env, 2, "own.jar", own_jar, side="client")
    file = _hosted(env, hosted_jar, url=f"{_CDN}/sodium-fabric-0.5.3.jar")

    resp = _client(env).get(env.url)

    assert resp.status_code == 200
    assert resp.headers["content-type"] == _MEDIA_TYPE
    with zipfile.ZipFile(io.BytesIO(resp.content)) as pack:
        assert pack.namelist() == [
            "client-overrides/mods/own.jar",
            "modrinth.index.json",
        ]
        assert pack.read("client-overrides/mods/own.jar") == own_jar
        raw = pack.read("modrinth.index.json")
    index = json.loads(raw)
    assert index["formatVersion"] == 1
    assert index["game"] == "minecraft"
    assert index["name"] == "survival"
    assert index["files"] == [
        {
            "path": "mods/sodium.jar",
            "hashes": {"sha1": file.sha1, "sha512": file.sha512},
            "env": {"client": "required", "server": "required"},
            "downloads": [file.url],
            "fileSize": len(hosted_jar),
        }
    ]
    # The pack reads back through the import's own parser.
    assert [f.path for f in parse_index(raw).files] == ["mods/sodium.jar"]


@pytest.mark.parametrize(
    ("server_type", "loader"),
    [(ServerType.FABRIC, "fabric-loader"), (ServerType.FORGE, "forge")],
)
async def test_the_dependencies_name_the_loader_at_its_resolved_version(
    server_type: ServerType, loader: str
) -> None:
    env = _env(server_type)
    _mod(env, 1, "mod.jar", b"mod-bytes", side="both")

    with await _pack(env) as pack:
        index = _index(pack)

    assert index["dependencies"] == {
        "minecraft": "1.20.1",
        loader: _LOADER_VERSIONS[server_type],
    }
    assert env.loader_versions.calls == [(server_type.value, "1.20.1")]


async def test_a_url_off_the_allowed_host_and_a_row_with_no_sha512_are_embedded() -> (
    None
):
    env = _env()
    plain = b"over-plain-http"
    elsewhere = b"on-another-host"
    unhashed = b"no-sha512-recorded"
    _mod(env, 1, "plain.jar", plain, side="both")
    _mod(env, 2, "elsewhere.jar", elsewhere, side="both")
    _mod(env, 3, "unhashed.jar", unhashed, side="client", hashed=False)
    _hosted(env, plain, url="http://cdn.modrinth.com/data/x/versions/y/plain.jar")
    _hosted(env, elsewhere, url="https://example.com/elsewhere.jar")

    with await _pack(env) as pack:
        index = _index(pack)
        names = pack.namelist()
        assert pack.read("overrides/mods/plain.jar") == plain

    assert index["files"] == []
    assert names == [
        "overrides/mods/plain.jar",
        "overrides/mods/elsewhere.jar",
        "client-overrides/mods/unhashed.jar",
        "modrinth.index.json",
    ]


# A file of Modrinth's lookup answer, changed one field at a time.
_MALFORMED_FILES: dict[str, Callable[[dict[str, Any]], object]] = {
    "size null": lambda file: file.update(size=None),
    "no size": lambda file: file.pop("size"),
    "no sha1": lambda file: file["hashes"].pop("sha1"),
    "url not a string": lambda file: file.update(url=123),
}


@pytest.mark.parametrize("change", list(_MALFORMED_FILES), ids=list(_MALFORMED_FILES))
def test_a_lookup_file_the_index_cannot_list_is_embedded_or_502(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    env = _env()
    jar = b"mod-bytes"
    _mod(env, 1, "mod.jar", jar, side="both")
    sha512 = hashlib.sha512(jar).hexdigest()
    file: dict[str, Any] = {
        "url": f"{_CDN}/mod.jar",
        "filename": "mod.jar",
        "size": len(jar),
        "hashes": {"sha1": hashlib.sha1(jar).hexdigest(), "sha512": sha512},
        "primary": True,
    }
    _MALFORMED_FILES[change](file)
    answer = {sha512: {"id": "v", "project_id": "p", "files": [file]}}
    _route_to(monkeypatch, lambda _request: httpx2.Response(200, json=answer))
    env.use_case = replace(env.use_case, catalog=ModrinthCatalog())

    resp = _client(env).get(env.url)

    if change in ("size null", "url not a string"):
        # The adapter refuses the answer's shape, as for any lookup.
        assert resp.status_code == 502
        assert resp.json()["reason"] == "catalog_upstream_failed"
        return
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as pack:
        raw = pack.read("modrinth.index.json")
        assert pack.read("overrides/mods/mod.jar") == jar
    assert parse_index(raw).files == []


async def test_two_mods_of_one_name_take_the_names_mods_zip_gives_them() -> None:
    env = _env()
    first = b"first-mod-jar"
    second = b"second-mod-jar"
    plugins = [
        _mod(env, 1, "mod.jar", first, side="both"),
        _mod(env, 2, "mod.jar", second, side="client"),
    ]
    _hosted(env, first, url=f"{_CDN}/mod.jar")

    with await _pack(env) as pack:
        listed = [file["path"] for file in _index(pack)["files"]]
        embedded = [n for n in pack.namelist() if n != "modrinth.index.json"]
    zipped = b"".join(
        [chunk async for chunk in stream_client_modpack(env.cache, plugins)]
    )
    with zipfile.ZipFile(io.BytesIO(zipped)) as mods_zip:
        mods_zip_names = mods_zip.namelist()

    assert listed == ["mods/mod.jar"]
    assert embedded == ["client-overrides/mods/mod (1).jar"]
    assert mods_zip_names == ["mods/mod.jar", "mods/mod (1).jar"]


@pytest.mark.parametrize("server_type", [ServerType.PAPER, ServerType.VANILLA])
def test_a_paper_or_vanilla_server_is_422(server_type: ServerType) -> None:
    env = _env(server_type)

    resp = _client(env).get(env.url)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "unsupported_server_type"
    assert env.loader_versions.calls == []


def test_a_member_without_plugin_read_is_403() -> None:
    env = _env()
    _mod(env, 1, "mod.jar", b"mod-bytes", side="both")

    resp = _client(env, allow=False).get(env.url)

    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("lookup_fails", "loader_error", "status", "reason"),
    [
        (True, None, 502, "catalog_upstream_failed"),
        (False, CatalogUnavailableError("x"), 503, "catalog_unavailable"),
    ],
)
def test_an_upstream_failure_answers_a_status_and_no_pack(
    lookup_fails: bool,
    loader_error: Exception | None,
    status: int,
    reason: str,
) -> None:
    env = _env(
        catalog=FakeCatalogProvider(unavailable=lookup_fails),
        loader_error=loader_error,
    )
    _mod(env, 1, "mod.jar", b"mod-bytes", side="both")

    resp = _client(env).get(env.url)

    assert resp.status_code == status
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["reason"] == reason


@pytest.mark.parametrize("download", ["mrpack", "download"])
def test_a_409_names_every_mod_whose_jar_is_missing(download: str) -> None:
    env = _env()
    _mod(env, 0, "held.jar", b"held-bytes", side="both")
    missing = [
        _mod(env, 1, "one.jar", b"one", side="client", cached=False),
        _mod(env, 2, "two.jar", b"two", side="client", cached=False),
    ]
    modpack = DownloadClientModpack(uow=env.uow, cache=env.cache)
    _shared_app.dependency_overrides[get_download_client_modpack] = lambda: modpack

    resp = _client(env).get(env.url.replace("mrpack", download))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "plugin_jar_missing"
    assert resp.json()["plugins"] == [
        {"id": str(mod.id.value), "display_name": mod.display_name} for mod in missing
    ]


@pytest.mark.parametrize("download", ["mrpack", "download"])
def test_a_download_is_refused_while_a_restore_owes_its_steps(download: str) -> None:
    # Until the restore's steps run, the rows can still be the mods from before it.
    env = _env()
    _mod(env, 1, "mod.jar", b"mod-bytes", side="both")
    env.uow.servers.by_id[env.server.id].restore_incomplete = True
    modpack = DownloadClientModpack(uow=env.uow, cache=env.cache)
    _shared_app.dependency_overrides[get_download_client_modpack] = lambda: modpack
    client = _client(env)
    url = env.url.replace("mrpack", download)

    resp = client.get(url)
    probed = client.head(url)

    assert resp.status_code == probed.status_code == 503
    assert resp.json()["reason"] == "seed_failed"
    assert env.cache.opens == []


class _StoreDownAtThePublish(FakeBackupArchiveStore):
    """Runs the restore's fence, then fails before the publish, as an outage does."""

    async def restore(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        storage_ref: str,
        force: bool = False,
        fence: Callable[[], Awaitable[None]] | None = None,
        check_properties: Callable[[bytes | None], Awaitable[None]] | None = None,
    ) -> int:
        if fence is not None:
            await fence()
        raise BackupStorageUnavailableError(str(server_id.value))


@pytest.mark.parametrize("download", ["mrpack", "download"])
def test_a_restore_that_published_nothing_leaves_the_downloads_working(
    download: str,
) -> None:
    # The store failed before it published, so the mods are the ones the rows name.
    env = _env()
    _mod(env, 1, "mod.jar", b"mod-bytes", side="both")
    backup = Backup(
        id=BackupId.new(),
        server_id=env.server.id,
        storage_ref="ref",
        size_bytes=None,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=_NOW,
    )
    env.uow.backups.seed(backup)
    restore = RestoreBackup(
        uow=env.uow,
        backup_store=_StoreDownAtThePublish(),
        ownership=FakeStoreOwnership(),
    )
    with pytest.raises(BackupStorageUnavailableError):
        asyncio.run(
            restore(
                community_id=env.server.community_id,
                server_id=env.server.id,
                backup_id=backup.id,
            )
        )
    modpack = DownloadClientModpack(uow=env.uow, cache=env.cache)
    _shared_app.dependency_overrides[get_download_client_modpack] = lambda: modpack
    client = _client(env)
    url = env.url.replace("mrpack", download)

    resp = client.get(url)
    probed = client.head(url)

    assert resp.status_code == probed.status_code == 200


def test_head_answers_the_gets_headers_and_calls_nothing() -> None:
    served_env = _env()
    _mod(served_env, 1, "own.jar", b"own-bytes", side="client")
    served = _client(served_env).get(served_env.url)

    # Every upstream fails, so a probe that reached one would not be a 200.
    env = _env(
        catalog=FakeCatalogProvider(unavailable=True),
        loader_error=CatalogUnavailableError("x"),
    )
    _mod(env, 1, "own.jar", b"own-bytes", side="client", cached=False)
    probed = _client(env).head(env.url)

    assert probed.status_code == served.status_code == 200
    assert probed.content == b""
    for name in ("content-type", "content-disposition", "cache-control"):
        assert probed.headers[name] == served.headers[name], name
    assert probed.headers["content-disposition"] == (
        "attachment; filename=\"survival.mrpack\"; filename*=UTF-8''survival.mrpack"
    )
    assert "content-length" not in probed.headers
    assert env.loader_versions.calls == []
    assert env.cache.opens == []
