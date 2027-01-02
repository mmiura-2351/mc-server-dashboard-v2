"""Endpoint tests for creating a server from a ``.mrpack``, uploaded or picked from
Modrinth.

Each request runs the real :class:`CreateServerFromModpack` over in-memory
fakes: the catalog, the CDN, the plugin cache, the file store and the unit of
work. A test of a catalog route that runs the real catalog adapters answers
their requests with a mock transport. No test reaches Modrinth or its CDN.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import errno
import hashlib
import io
import json
import logging
import tempfile
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from typing import Any, BinaryIO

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
    get_archive_upload_admission,
    get_catalog_provider,
    get_create_server,
    get_create_server_from_modpack,
    get_current_user,
    get_membership_visibility,
    get_permission_checker,
    get_servers_file_store,
)
from mc_server_dashboard_api.gc_pass import ResumePoint
from mc_server_dashboard_api.servers.application import modpack
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.files import (
    MAX_EDIT_BYTES,
    ArchiveSpill,
    SpilledMember,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.modpack import (
    CreateServerFromModpack,
)
from mc_server_dashboard_api.servers.application.mrpack import MAX_DOWNLOAD_URL_CHARS
from mc_server_dashboard_api.servers.application.plugin_cache_gc import (
    GC_SAFETY_WINDOW,
    LivePluginCacheReferences,
    RunPluginCacheGc,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import FileTooLargeError
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.server_properties import RCON_PORT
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
from mc_server_dashboard_api.versions.adapters import ssrf_guard
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import (
    FakeCatalogProvider,
    FakeClock,
    FakeFileStore,
    FakePluginCacheStore,
    FakeUnitOfWork,
    FakeVersionValidator,
)
from tests.servers.test_backup_plugin_reconcile import _fabric_jar
from tests.servers.test_export_import import _server
from tests.store_ownership import FakeStoreOwnership

_NOW = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.UTC)
_COMMUNITY = uuid.uuid4()
_URL = f"/api/communities/{_COMMUNITY}/servers/modpack"
_RCON_PASSWORD = "rcon-token"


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


@dataclass
class _Env:
    uow: FakeUnitOfWork
    file_store: FakeFileStore
    catalog: FakeCatalogProvider
    cache: FakePluginCacheStore
    clock: FakeClock
    use_case: CreateServerFromModpack


def _env(**caps: int) -> _Env:
    uow, file_store, clock = FakeUnitOfWork(), FakeFileStore(), FakeClock(_NOW)
    catalog, cache = FakeCatalogProvider(), FakePluginCacheStore(clock=clock.now)
    create_server = CreateServer(
        uow=uow,
        clock=clock,
        version_validator=FakeVersionValidator(),
        file_store=file_store,
        port_range=PortRange(start=25565, end=25664),
        token_generator=lambda: _RCON_PASSWORD,
    )
    use_case = CreateServerFromModpack(
        create_server=create_server,
        file_store=file_store,
        catalog=catalog,
        cache=cache,
        **caps,  # type: ignore[arg-type]
    )
    return _Env(uow, file_store, catalog, cache, clock, use_case)


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _client(env: _Env, *, allow: bool = True) -> TestClient:
    app = _shared_app
    user = make_user()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_membership_visibility] = _Visibility
    app.dependency_overrides[get_permission_checker] = lambda: _Checker(allow=allow)
    app.dependency_overrides[get_create_server_from_modpack] = lambda: env.use_case
    return enter_client(TestClient(app))


def _post(
    client: TestClient, pack: bytes, *, accept_eula: bool = False
) -> httpx2.Response:
    return client.post(
        _URL,
        files={"file": ("pack.mrpack", pack, "application/x-modrinth-modpack+zip")},
        data={"name": "pack-server", "accept_eula": str(accept_eula).lower()},
    )


def _url(path: str, content: bytes) -> str:
    key = hashlib.sha256(content).hexdigest()[:8]
    return f"https://cdn.modrinth.com/data/{key}/versions/1/{path.rsplit('/', 1)[-1]}"


def _entry(
    path: str,
    content: bytes,
    *,
    environment: dict[str, str] | None = None,
    **fields: object,
) -> dict[str, object]:
    """An index entry for ``content`` at ``path``; ``fields`` replace its own."""

    entry: dict[str, object] = {
        "path": path,
        "hashes": {
            "sha1": hashlib.sha1(content).hexdigest(),
            "sha512": hashlib.sha512(content).hexdigest(),
        },
        "downloads": [_url(path, content)],
        "fileSize": len(content),
    }
    if environment is not None:
        entry["env"] = environment
    return {**entry, **fields}


def _served(env: _Env, path: str, content: bytes, **fields: Any) -> dict[str, object]:
    """:func:`_entry`, with ``content`` on the fake CDN at its URL."""

    entry = _entry(path, content, **fields)
    env.catalog.seed_file(_url(path, content), content)
    return entry


def _index(
    files: list[dict[str, object]] | None = None,
    *,
    dependencies: dict[str, str] | None = None,
    **fields: object,
) -> dict[str, object]:
    return {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "1.2.3",
        "name": "Test Pack",
        "dependencies": dependencies
        or {"minecraft": "1.20.1", "fabric-loader": "0.16.10"},
        "files": files or [],
        **fields,
    }


def _mrpack(
    index: dict[str, object] | bytes | None,
    members: dict[str, bytes] | None = None,
) -> bytes:
    """A ``.mrpack`` with ``index`` (``None``: no index) and ``members``."""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        if index is not None:
            raw = index if isinstance(index, bytes) else json.dumps(index).encode()
            zf.writestr("modrinth.index.json", raw)
        for name, data in (members or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _known(
    env: _Env,
    content: bytes,
    *,
    project_id: str,
    server_side: str = "optional",
) -> None:
    """Seed a Modrinth project whose version holds ``content``."""

    env.catalog.seed_project(
        CatalogProject(
            project_id=project_id,
            slug=f"slug-{project_id}",
            title=f"Title {project_id}",
            description=f"About {project_id}",
            body="",
            author="someone",
            icon_url=None,
            downloads=0,
            categories=[],
            game_versions=["1.20.1"],
            loaders=["fabric"],
            client_side="required",
            server_side=server_side,
        ),
        [
            CatalogVersion(
                version_id=f"{project_id}-v",
                version_number="1.0.0",
                name="1.0.0",
                game_versions=["1.20.1"],
                loaders=["fabric"],
                files=[
                    CatalogFile(
                        url=_url("x.jar", content),
                        filename="x.jar",
                        size=len(content),
                        sha512=hashlib.sha512(content).hexdigest(),
                        primary=True,
                    )
                ],
                date_published="2026-01-01T00:00:00Z",
            )
        ],
    )


def _rows(env: _Env) -> dict[str, ServerPlugin]:
    return {row.rel_path: row for row in env.uow.plugins.by_id.values()}


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def test_a_fabric_pack_creates_a_fabric_server_of_the_index_version() -> None:
    env = _env()

    resp = _post(_client(env), _mrpack(_index()))

    assert resp.status_code == 201, resp.text
    server = resp.json()["server"]
    assert (server["server_type"], server["mc_version"]) == ("fabric", "1.20.1")
    [stored] = env.uow.servers.by_id.values()
    assert (stored.server_type, stored.mc_version) == (ServerType.FABRIC, "1.20.1")


def test_the_answer_names_the_pack_and_counts_what_was_done() -> None:
    env = _env()
    pack = _mrpack(
        _index(
            [
                _served(env, "mods/a.jar", b"jar a"),
                _served(
                    env, "mods/b.jar", b"jar b", environment={"server": "unsupported"}
                ),
                _served(env, "config/c.json", b"{}"),
                _served(
                    env,
                    "resourcepacks/r.zip",
                    b"rp",
                    environment={"server": "unsupported"},
                ),
            ]
        ),
        {"overrides/config/d.toml": b"d"},
    )

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    assert resp.json()["modpack"] == {
        "name": "Test Pack",
        "version_id": "1.2.3",
        "loader": "fabric-loader",
        "loader_version": "0.16.10",
        "mods": 2,
        "client_only": 1,
        "files": 2,
        "skipped": 1,
    }


def test_the_working_set_holds_the_overrides_at_their_stripped_paths() -> None:
    env = _env()
    pack = _mrpack(
        _index(),
        {
            # Before the member it replaces: the folder decides, not the order.
            "server-overrides/config/b.toml": b"from server-overrides",
            "overrides/config/a.toml": b"from overrides",
            "overrides/config/b.toml": b"from overrides",
            "client-overrides/options.txt": b"from client-overrides",
        },
    )

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    assert env.file_store.files["config/a.toml"] == b"from overrides"
    assert env.file_store.files["config/b.toml"] == b"from server-overrides"
    assert "options.txt" not in env.file_store.files
    assert not [p for p in env.file_store.files if "overrides" in p]


@pytest.mark.parametrize("accept_eula", [False, True])
def test_the_packs_properties_get_the_servers_keys_and_its_eula_is_left_out(
    accept_eula: bool,
) -> None:
    env = _env()
    pack = _mrpack(
        _index(),
        {
            "overrides/server.properties": (
                b"server-port=1\nenable-rcon=false\nrcon.port=2\nmotd=From the pack\n"
            ),
            "overrides/eula.txt": b"eula=true\n# the pack's own\n",
        },
    )

    resp = _post(_client(env), pack, accept_eula=accept_eula)

    assert resp.status_code == 201, resp.text
    lines = env.file_store.files["server.properties"].decode().splitlines()
    port = resp.json()["server"]["game_port"]
    assert f"server-port={port}" in lines
    assert "enable-rcon=true" in lines
    assert f"rcon.port={RCON_PORT}" in lines
    assert f"rcon.password={_RCON_PASSWORD}" in lines
    assert "motd=From the pack" in lines
    if accept_eula:
        assert env.file_store.files["eula.txt"] == b"eula=true\n"
    else:
        assert "eula.txt" not in env.file_store.files


@pytest.mark.parametrize(
    ("properties", "value"),
    [(b"motd=Pack\n", "false"), (b"motd=Pack\nsync-chunk-writes=true\n", "true")],
    ids=["pack_leaves_it_out", "pack_sets_it"],
)
def test_the_packs_properties_get_the_sync_chunk_writes_default(
    properties: bytes, value: str
) -> None:
    env = _env()
    pack = _mrpack(_index(), {"overrides/server.properties": properties})

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    lines = env.file_store.files["server.properties"].decode().splitlines()
    assert "motd=Pack" in lines
    assert [line for line in lines if line.startswith("sync-chunk-writes")] == [
        f"sync-chunk-writes={value}"
    ]


def test_a_known_jar_is_a_modrinth_row_with_its_bytes_at_its_path() -> None:
    env = _env()
    jar = b"sodium jar"
    _known(env, jar, project_id="AANobbMI")
    sha512 = hashlib.sha512(jar).hexdigest()
    # Modrinth matches a lowercase hash only, so the index's case is dropped.
    entry = _served(
        env,
        "mods/sodium.jar",
        jar,
        hashes={"sha512": sha512.upper()},
    )

    resp = _post(_client(env), _mrpack(_index([entry])))

    assert resp.status_code == 201, resp.text
    row = _rows(env)["mods/sodium.jar"]
    assert row.source is PluginSource.MODRINTH
    assert (row.source_project_id, row.source_version_id, row.version_number) == (
        "AANobbMI",
        "AANobbMI-v",
        "1.0.0",
    )
    assert row.checksum_sha512 == sha512
    assert row.display_name == "Title AANobbMI"
    assert env.file_store.files["mods/sodium.jar"] == jar


def test_an_unknown_jar_and_an_override_jar_are_unknown_rows() -> None:
    env = _env()
    pack = _mrpack(
        _index([_served(env, "mods/unknown.jar", b"unknown jar")]),
        {"overrides/mods/local.jar": b"override jar"},
    )

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    rows = _rows(env)
    assert {path: row.source for path, row in rows.items()} == {
        "mods/unknown.jar": PluginSource.UNKNOWN,
        "mods/local.jar": PluginSource.UNKNOWN,
    }
    assert rows["mods/local.jar"].checksum_sha512 == (
        hashlib.sha512(b"override jar").hexdigest()
    )
    assert env.file_store.files["mods/unknown.jar"] == b"unknown jar"
    assert env.file_store.files["mods/local.jar"] == b"override jar"


def test_a_client_only_jar_is_a_cached_client_row_not_deployed() -> None:
    env = _env()
    by_env, by_project = b"marked by env", b"marked by project"
    _known(env, by_project, project_id="CLIENT01", server_side="unsupported")
    pack = _mrpack(
        _index(
            [
                _served(
                    env,
                    "mods/by-env.jar",
                    by_env,
                    environment={"server": "unsupported"},
                ),
                _served(env, "mods/by-project.jar", by_project),
            ]
        )
    )

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    rows = _rows(env)
    for path, content in (
        ("mods/by-env.jar", by_env),
        ("mods/by-project.jar", by_project),
    ):
        assert rows[path].side == "client"
        assert env.cache.blobs[_sha256(content)] == content
        assert path not in env.file_store.files


async def test_a_creation_cut_off_before_its_plugin_rows_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env()
    pack = _mrpack(_index([_served(env, "mods/a.jar", b"a")]))

    async def cut_off(_: ServerPlugin) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(env.uow.plugins, "add", cut_off)
    with pytest.raises(asyncio.CancelledError):
        await env.use_case(
            community_id=ServersCommunityId(_COMMUNITY),
            name="pack-server",
            content=io.BytesIO(pack),
        )

    [server] = env.uow.servers.by_id.values()
    assert server.creation_incomplete is True


def test_a_pack_with_geyser_and_no_free_bedrock_port_says_so() -> None:
    env = _env()
    env.use_case = replace(
        env.use_case, bedrock_port_range=PortRange(start=19132, end=19132)
    )
    holder = _server(community_id=_COMMUNITY, server_id=uuid.uuid4())
    holder.bedrock_port = 19132
    env.uow.servers.seed(holder)
    jar = _fabric_jar("geyser-fabric")

    resp = _post(_client(env), _mrpack(_index([_served(env, "mods/geyser.jar", jar)])))

    assert resp.status_code == 503, resp.text
    assert resp.json()["reason"] == "bedrock_port_range_exhausted"
    [server] = [s for s in env.uow.servers.by_id.values() if s.id != holder.id]
    assert resp.json()["server_id"] == str(server.id.value)
    assert server.creation_incomplete is True


def test_a_file_outside_mods_is_a_plain_file_and_a_client_only_one_is_not_fetched() -> (
    None
):
    env = _env()
    shader = _served(
        env,
        "shaderpacks/s.zip",
        b"shader",
        environment={"client": "required", "server": "unsupported"},
    )
    pack = _mrpack(_index([_served(env, "config/x.json", b"{}"), shader]))

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    assert env.file_store.files["config/x.json"] == b"{}"
    assert _rows(env) == {}
    assert "shaderpacks/s.zip" not in env.file_store.files
    assert _url("shaderpacks/s.zip", b"shader") not in env.catalog.downloads


@pytest.mark.parametrize("path", ["mods/a.jar", "config/a.json"])
def test_a_download_with_another_sha512_is_502_and_creates_nothing(
    path: str,
) -> None:
    env = _env()
    entry = _entry(path, b"what the index names")
    env.catalog.seed_file(_url(path, b"what the index names"), b"what the CDN sends")

    resp = _post(_client(env), _mrpack(_index([entry])))

    assert resp.status_code == 502
    assert resp.json()["reason"] == "checksum_mismatch"
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize(
    ("url", "host"),
    [
        pytest.param("https://example.com/a.jar", "example.com", id="other-host"),
        pytest.param("http://cdn.modrinth.com/a.jar", "cdn.modrinth.com", id="http"),
        pytest.param("https://github.com/a.jar", "github.com", id="adapter-host"),
        # URLs the download could not send: refused here, not a 500 there.
        pytest.param("https://[x", "", id="unparsable-host"),
        pytest.param("https://cdn.modrinth.com:x/a.jar", "cdn.modrinth.com", id="port"),
        pytest.param(
            "https://cdn.modrinth.com/a\x00.jar", "cdn.modrinth.com", id="nul"
        ),
        pytest.param(
            "https://cdn.modrinth.com/" + "a" * MAX_DOWNLOAD_URL_CHARS,
            "cdn.modrinth.com",
            id="too-long",
        ),
    ],
)
def test_a_file_with_no_allowed_url_is_422_before_any_download(
    url: str, host: str
) -> None:
    env = _env()
    pack = _mrpack(
        _index(
            [
                _served(env, "mods/fine.jar", b"fine"),
                _entry("mods/a.jar", b"a", downloads=[url]),
            ]
        )
    )

    resp = _post(_client(env), pack)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "modpack_host_not_allowed"
    assert resp.json()["host"] == host
    assert env.catalog.downloads == []
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize("path", ["../x", "/x", "config\\x", "C:/x", "config/../../x"])
def test_a_files_path_that_leaves_the_instance_is_422_invalid_path(path: str) -> None:
    env = _env()

    resp = _post(_client(env), _mrpack(_index([_entry(path, b"x")])))

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"
    assert env.uow.servers.by_id == {}


def _symlink_member(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr = (0o120777 << 16) & 0xFFFF0000
    return info


@pytest.mark.parametrize("case", ["symlink", "traversal"])
def test_an_override_member_that_is_a_link_or_leaves_is_422_invalid_path(
    case: str,
) -> None:
    env = _env()
    buf = io.BytesIO(_mrpack(_index()))
    with zipfile.ZipFile(buf, mode="a") as zf:
        if case == "symlink":
            zf.writestr(_symlink_member("overrides/config/link"), b"/etc/passwd")
        else:
            zf.writestr("overrides/../../x", b"x")

    resp = _post(_client(env), buf.getvalue())

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize(
    ("dependencies", "loaders"),
    [
        pytest.param({"quilt-loader": "0.26.0"}, ["quilt-loader"], id="quilt"),
        pytest.param({"neoforge": "21.1.1"}, ["neoforge"], id="neoforge"),
        pytest.param({}, [], id="none"),
        pytest.param(
            {"fabric-loader": "0.16.10", "forge": "47.4.29"},
            ["fabric-loader", "forge"],
            id="two",
        ),
        pytest.param({"liteloader": "1"}, ["liteloader"], id="unknown"),
    ],
)
def test_a_loader_with_no_server_type_is_422_naming_the_loaders(
    dependencies: dict[str, str], loaders: list[str]
) -> None:
    env = _env()
    index = _index(dependencies={"minecraft": "1.20.1", **dependencies})

    resp = _post(_client(env), _mrpack(index))

    assert resp.status_code == 422
    assert resp.json()["reason"] == "unsupported_modpack_loader"
    assert resp.json()["loaders"] == loaders
    assert env.uow.servers.by_id == {}


def _nested(depth: int) -> bytes:
    return b'{"formatVersion": 1, "x": ' + b"[" * depth + b"]" * depth + b"}"


@pytest.mark.parametrize(
    "index",
    [
        pytest.param(None, id="no-index"),
        pytest.param(_index(formatVersion=2), id="format-version"),
        pytest.param(
            _index([_entry("mods/a.jar", b"a", hashes={"sha1": "0" * 40})]),
            id="no-sha512",
        ),
        pytest.param(b"not json", id="not-json"),
        pytest.param(b"[]", id="not-an-object"),
        pytest.param(_nested(100_000), id="nested-too-deep"),
        pytest.param(_index(formatVersion=True), id="format-version-bool"),
        pytest.param(_index(game="other"), id="game"),
        pytest.param(_index(dependencies={"fabric-loader": "1"}), id="no-minecraft"),
        pytest.param(_index([_entry("a", b"a", fileSize=-1)]), id="negative-size"),
        pytest.param(_index([_entry("a", b"a", downloads=[])]), id="no-url"),
        pytest.param(
            _index([_entry("a", b"a"), _entry("./a", b"b")]), id="duplicate-path"
        ),
        pytest.param(json.dumps(_index(name="\ud800")).encode(), id="lone-surrogate"),
    ],
)
def test_a_malformed_index_is_422_invalid_modpack_index(
    index: dict[str, object] | bytes | None,
) -> None:
    env = _env()

    resp = _post(_client(env), _mrpack(index, {"overrides/a.txt": b"a"}))

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_modpack_index"
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize(
    "limit", ["index", "files", "declared", "downloaded", "one-file"]
)
def test_a_pack_past_a_modpack_limit_is_413_modpack_too_large(
    limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    caps = {
        "index": {"max_index_bytes": 64},
        "files": {"max_files": 1},
        "declared": {"max_download_bytes": 15},
        "downloaded": {"max_download_bytes": 15},
        "one-file": {},
    }[limit]
    env = _env(**caps)
    if limit == "one-file":
        # The adapter stops a download past its 512 MiB, one file's limit.
        async def too_large(url: str) -> bytes:
            raise FileTooLargeError(url)

        monkeypatch.setattr(env.catalog, "download_file", too_large)
    # The downloaded case declares one byte a file and sends ten: the bytes
    # received are what is counted.
    size = {"fileSize": 1} if limit == "downloaded" else {}
    files = [
        _served(env, f"config/{n}.txt", f"ten bytes{n}".encode(), **size)
        for n in range(2)
    ]

    resp = _post(_client(env), _mrpack(_index(files)))

    assert resp.status_code == 413
    assert resp.json()["reason"] == "modpack_too_large"
    assert env.uow.servers.by_id == {}
    if limit not in ("downloaded", "one-file"):
        assert env.catalog.downloads == []


class _Monotonic:
    """A clock for ``modpack``'s ``time.monotonic``, moved by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.mark.parametrize("when", ["before-the-first-download", "in-the-last"])
def test_a_fetch_past_its_time_limit_is_502_and_creates_nothing(
    when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fetch and the publish are bounded at 45 minutes together, inside the
    # plugin-cache GC's hour. A limit passed before the first download stops
    # it; one passed in the last download stops the creation before the row.
    clock = _Monotonic()
    monkeypatch.setattr(modpack, "time", clock)
    env = _env(time_limit_seconds=-1 if when == "before-the-first-download" else 60)
    entry = _served(env, "config/a.txt", b"a")
    download = env.catalog.download_file

    async def slow(url: str) -> bytes:
        clock.now += 61
        return await download(url)

    monkeypatch.setattr(env.catalog, "download_file", slow)

    resp = _post(_client(env), _mrpack(_index([entry])))

    assert resp.status_code == 502
    assert resp.json()["reason"] == "catalog_upstream_failed"
    assert env.uow.servers.by_id == {}
    assert len(env.catalog.downloads) == (
        0 if when == "before-the-first-download" else 1
    )


@pytest.mark.parametrize(
    "cap", ["max_unpacked_bytes", "max_entries", "max_jar_bytes", "directory"]
)
def test_an_archive_past_its_unpacked_member_or_jar_cap_is_413_file_too_large(
    cap: str,
) -> None:
    # The archive and entry bombs: the extraction the import runs, with the
    # pack's own caps. And an override jar, which is read whole to ingest it.
    if cap == "directory":
        # A zip directory past 2 KiB for each member the cap admits, refused
        # before the archive is opened, as the import refuses it.
        env = _env(max_entries=4)
        buf = io.BytesIO(_mrpack(_index()))
        with zipfile.ZipFile(buf, mode="a") as zf:
            info = zipfile.ZipInfo("overrides/a")
            info.comment = b"c" * 8 * 1024
            zf.writestr(info, b"a")
        pack = buf.getvalue()
    else:
        env = _env(**{cap: 3})
        # Four members, one a jar of four bytes, and more than three bytes in all.
        members = {
            "overrides/mods/a.jar": b"jar!",
            "overrides/b": b"b",
            "overrides/c": b"c",
        }
        pack = _mrpack(_index(), members)

    resp = _post(_client(env), pack)

    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize(
    ("members", "files", "reason"),
    [
        pytest.param(
            {"overrides/server.properties/x": b"x"},
            [],
            "platform_managed_path",
            id="dir-at-properties",
        ),
        pytest.param(
            {"overrides/.mcsd_generation": b"x"}, [], "reserved_name", id="reserved"
        ),
        pytest.param(
            {"overrides/" + "d/" * 129 + "x": b"x"}, [], "path_too_deep", id="deep"
        ),
        pytest.param(
            {"overrides/config/x": b"x"},
            [("config", b"c")],
            "invalid_path",
            id="file-and-directory",
        ),
        pytest.param(
            {"overrides/mods/a.jar/x": b"x"}, [], "invalid_path", id="below-a-jar"
        ),
        pytest.param({"overrides/mods": b"x"}, [], "invalid_path", id="content-dir"),
        pytest.param(
            {"overrides/eula.txt/x": b"x"}, [], "invalid_path", id="below-the-eula"
        ),
        pytest.param(
            {"overrides/a\x01b": b"x"}, [], "invalid_path", id="control-character"
        ),
        pytest.param(
            {"overrides/mods/" + "a" * 250 + ".jar": b"x"},
            [],
            "invalid_filename",
            id="jar-name-too-long",
        ),
    ],
)
def test_a_path_the_working_set_cannot_hold_is_422_and_creates_nothing(
    members: dict[str, bytes], files: list[tuple[str, bytes]], reason: str
) -> None:
    env = _env()
    entries = [_served(env, path, content) for path, content in files]

    resp = _post(_client(env), _mrpack(_index(entries), members))

    assert resp.status_code == 422
    assert resp.json()["reason"] == reason
    assert env.catalog.downloads == []
    assert env.uow.servers.by_id == {}


def test_with_no_plugin_cache_the_route_is_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _env()
    client = _client(env)
    # The real assembly, over the fakes, on a backend with no plugin cache.
    del _shared_app.dependency_overrides[get_create_server_from_modpack]
    _shared_app.dependency_overrides[get_create_server] = lambda: (
        env.use_case.create_server
    )
    _shared_app.dependency_overrides[get_servers_file_store] = lambda: env.file_store
    _shared_app.dependency_overrides[get_catalog_provider] = lambda: env.catalog
    monkeypatch.setattr(_shared_app.state, "plugin_cache_store", None, raising=False)

    resp = _post(client, _mrpack(_index()))

    assert resp.status_code == 503
    assert resp.json()["reason"] == "plugin_cache_store_unavailable"
    assert env.uow.servers.by_id == {}


def test_with_every_archive_upload_slot_held_the_route_is_503() -> None:
    env = _env()
    client = _client(env)
    admission = ArchiveUploadAdmission(limit=1)
    _shared_app.dependency_overrides[get_archive_upload_admission] = lambda: admission

    with admission.slot():
        resp = _post(client, _mrpack(_index()))

    assert resp.status_code == 503
    assert resp.json()["reason"] == "upload_busy"
    assert env.uow.servers.by_id == {}


class _SpillFullOnAdd(ArchiveSpill):
    def add(self, path: str, data: bytes) -> SpilledMember:
        raise OSError(errno.ENOSPC, "No space left on device")


def _on_a_full_disk() -> BinaryIO:
    # A real buffered file whose every write fails with ENOSPC, so its flush and
    # its close meet the full disk too.
    return open("/dev/full", "w+b")  # noqa: SIM115


@pytest.mark.parametrize("step", ["unpack", "spill-a-download", "download-the-pack"])
def test_a_full_temporary_directory_is_507_and_creates_nothing(
    step: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env()
    pack = _mrpack(_index([_served(env, "config/c.json", b"{}")]))
    client = _client(env)
    caplog.set_level(logging.WARNING)

    if step == "download-the-pack":
        _pack_version(env, pack)
        monkeypatch.setattr(tempfile, "TemporaryFile", _on_a_full_disk)
        resp = client.post(_CATALOG_URL, json=_CATALOG_BODY)
    else:
        spill = (
            _SpillFullOnAdd
            if step == "spill-a-download"
            else lambda: ArchiveSpill(_file=_on_a_full_disk())
        )
        monkeypatch.setattr(modpack, "ArchiveSpill", spill)
        resp = _post(client, pack)

    assert resp.status_code == 507
    assert resp.json()["reason"] == "insufficient_storage"
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "ENOSPC" in record.getMessage()
    assert tempfile.gettempdir() in record.getMessage()
    assert env.uow.servers.by_id == {}
    assert env.file_store.files == {}


def test_a_member_without_server_create_is_403() -> None:
    env = _env()

    resp = _post(_client(env, allow=False), _mrpack(_index()))

    assert resp.status_code == 403
    assert env.uow.servers.by_id == {}


def test_a_taken_name_is_409_before_any_download() -> None:
    env = _env()
    env.uow.servers.seed(
        Server(
            id=ServerId(uuid.uuid4()),
            community_id=ServersCommunityId(_COMMUNITY),
            name=ServerName("pack-server"),
            mc_edition="java",
            mc_version="1.20.1",
            server_type=ServerType.FABRIC,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=None,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
            game_port=25565,
        )
    )
    pack = _mrpack(_index([_served(env, "mods/a.jar", b"a")]))

    resp = _post(_client(env), pack)

    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_name_exists"
    assert env.catalog.downloads == []
    assert len(env.uow.servers.by_id) == 1


def _properties_with_keys(size: int) -> bytes:
    """A ``server.properties`` of ``size`` bytes holding the port and RCON
    lines the creation gives the first server of ``_env``'s range, 109 bytes,
    with a 43-character password of its own, which it keeps, as it does the
    ``sync-chunk-writes``."""

    keys = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password="
        + b"p" * 43
        + b"\nsync-chunk-writes=true\n"
    )
    return keys + b"#" * (size - len(keys) - 1) + b"\n"


@pytest.mark.parametrize(
    ("properties", "created"),
    [
        (b"#" * (MAX_EDIT_BYTES + 1), False),
        (b"#" * (MAX_EDIT_BYTES - 1) + b"\n", False),
        (_properties_with_keys(MAX_EDIT_BYTES - 109 + 1), False),
        (_properties_with_keys(MAX_EDIT_BYTES - 109), True),
    ],
    ids=[
        "past_4_mib",
        "keys_take_it_past_4_mib",
        "a_start_takes_it_a_byte_past_4_mib",
        "a_start_leaves_it_at_4_mib",
    ],
)
@pytest.mark.parametrize("source", ["override", "download"])
def test_a_root_server_properties_that_would_pass_4_mib_is_413_and_creates_nothing(
    source: str, properties: bytes, created: bool
) -> None:
    # The Worker reads at most 4 MiB of server.properties at start. The pack's file is
    # refused before the row when it is past that, or when the keys the creation writes
    # would take it past, or the first start, which writes the port and RCON lines both
    # before and after the file's other lines, so a file holding them grows by 109
    # bytes.
    env = _env()
    if source == "override":
        pack = _mrpack(_index(), {"overrides/server.properties": properties})
    else:
        # Declared as one byte, so only the bytes received can refuse it.
        entry = _served(env, "server.properties", properties, fileSize=1)
        pack = _mrpack(_index([entry]))

    resp = _post(_client(env), pack)

    if created:
        assert resp.status_code == 201, resp.text
        assert env.file_store.files["server.properties"] == properties
    else:
        assert resp.status_code == 413
        assert resp.json()["reason"] == "file_too_large"
        assert env.uow.servers.by_id == {}
        assert env.file_store.files == {}


def _cached_row(env: _Env, *, claimed: bytes, content: bytes) -> None:
    """A row of a server elsewhere: ``claimed``'s SHA-512, and ``content`` cached."""

    env.cache.blobs[_sha256(content)] = content
    env.uow.plugins.seed(
        ServerPlugin(
            id=PluginId.new(),
            server_id=ServerId.new(),
            rel_path="mods/cached.jar",
            filename="cached.jar",
            display_name="cached.jar",
            description=None,
            loader_type=LoaderType.MOD,
            source=PluginSource.UNKNOWN,
            source_project_id=None,
            source_version_id=None,
            version_number=None,
            checksum_sha512=hashlib.sha512(claimed).hexdigest(),
            sha256=_sha256(content),
            size_bytes=len(content),
            enabled=True,
            installed_by=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )


def test_a_packs_hash_does_not_read_a_jar_uploaded_elsewhere() -> None:
    # Modrinth does not list the jar, so it may be another community's own upload,
    # whose SHA-512 the pack's author knows.
    env = _env()
    private = b"a jar uploaded by hand"
    _cached_row(env, claimed=private, content=private)
    entry = _entry("mods/x.jar", private)
    env.catalog.seed_file(_url("mods/x.jar", private), b"what the author has")

    resp = _post(_client(env), _mrpack(_index([entry])))

    assert resp.status_code == 502
    assert resp.json()["reason"] == "checksum_mismatch"
    assert env.catalog.downloads == [_url("mods/x.jar", private)]
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize("named_by_a_row", [None, b"cached jar", b"other jar"])
def test_a_jar_already_in_the_cache_is_written_to_it_again(
    named_by_a_row: bytes | None,
) -> None:
    env = _env()
    jar = b"cached jar"
    _known(env, jar, project_id="CACHED")
    sha256 = _sha256(jar)
    env.cache.blobs[sha256] = jar
    env.cache.modified_at[sha256] = _NOW - dt.timedelta(minutes=59)
    if named_by_a_row is not None:
        # The download cache serves the jar another server's row names, if it is the
        # file the pack asks for.
        _cached_row(env, claimed=jar, content=named_by_a_row)
    pack = _mrpack(_index([_served(env, "mods/cached.jar", jar)]))

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    assert env.cache.modified_at[sha256] == _NOW
    assert env.catalog.downloads == (
        [] if named_by_a_row == jar else [_url("mods/cached.jar", jar)]
    )


class _GcBetweenStoreAndRows(FakePluginCacheStore):
    """The GC's first delete waits until the creation has stored a jar, and the
    creation then waits for the end of the pass before it goes on to its rows."""

    def __init__(self, *, clock: Callable[[], dt.datetime]) -> None:
        super().__init__(clock=clock)
        self.gc_deleting = asyncio.Event()
        self.stored = asyncio.Event()
        self.gc_done = asyncio.Event()

    async def delete(self, sha256: str) -> None:
        if not self.gc_deleting.is_set():
            self.gc_deleting.set()
            await asyncio.wait_for(self.stored.wait(), timeout=10)
        await super().delete(sha256)

    async def put(
        self, sha256: str, stream: AsyncIterator[bytes], *, rewrite: bool = False
    ) -> None:
        if self.stored.is_set():
            await super().put(sha256, stream, rewrite=rewrite)
            return
        await asyncio.wait_for(self.gc_deleting.wait(), timeout=10)
        await super().put(sha256, stream, rewrite=rewrite)
        self.stored.set()
        await asyncio.wait_for(self.gc_done.wait(), timeout=10)


class _RowReferences(LivePluginCacheReferences):
    def __init__(self, env: _Env) -> None:
        self._env = env

    async def live(self) -> set[str]:
        return {row.sha256 for row in _rows(self._env).values() if row.sha256}


@pytest.mark.parametrize("source", ["download", "override"])
async def test_a_gc_pass_during_a_creation_leaves_every_row_its_jar(
    source: str,
) -> None:
    # A client-only jar has no other copy than its blob. The cache holds that blob
    # from an earlier creation, old and named by no row. The GC pass makes every
    # read it makes before a delete, the creation stores the jar, and the pass
    # deletes it before the creation adds its rows.
    env = _env()
    cache = _GcBetweenStoreAndRows(clock=env.clock.now)
    env.use_case = replace(env.use_case, cache=cache)
    jar = _fabric_jar("hud", environment="client")
    cache.blobs[_sha256(jar)] = jar
    cache.modified_at[_sha256(jar)] = _NOW - GC_SAFETY_WINDOW - dt.timedelta(hours=1)
    if source == "download":
        pack = _mrpack(_index([_served(env, "mods/hud.jar", jar)]))
    else:
        pack = _mrpack(_index(), {"overrides/mods/hud.jar": jar})
    gc = RunPluginCacheGc(
        cache=cache,
        references=_RowReferences(env),
        clock=env.clock,
        ownership=FakeStoreOwnership(),
        resume_point=ResumePoint(),
    )

    async def gc_pass() -> None:
        try:
            assert (await gc()).deleted == 1
        finally:
            cache.gc_done.set()

    created, _ = await asyncio.gather(
        env.use_case(
            community_id=ServersCommunityId(_COMMUNITY),
            name="pack-server",
            content=io.BytesIO(pack),
        ),
        gc_pass(),
    )

    assert created.server.creation_incomplete is False
    [row] = _rows(env).values()
    assert row.side == "client"
    assert row.sha256 == _sha256(jar)
    assert cache.blobs.get(_sha256(jar)) == jar


_CATALOG_URL = f"/api/communities/{_COMMUNITY}/servers/modpack/catalog"
_SEARCH_URL = f"/api/communities/{_COMMUNITY}/modpacks/search"
_PROJECT_URL = f"/api/communities/{_COMMUNITY}/modpacks/projects"
_PACK_URL = "https://cdn.modrinth.com/data/PackProj/versions/pack-v1/pack.mrpack"
_CATALOG_BODY = {"name": "pack-server", "project_id": "a-pack", "version_id": "pack-v1"}


def _modrinth(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> list[httpx2.Request]:
    """Answer every request of the real catalog adapters with ``handler``,
    each download host resolving to a public address. Returns the requests
    sent, which go to Modrinth's API or, pinned, to its CDN."""

    async def _public(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(ssrf_guard, "_async_resolve_host", _public)
    sent: list[httpx2.Request] = []

    def _record(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return handler(request)

    real_init = httpx2.AsyncClient.__init__

    def patched_init(self_client: httpx2.AsyncClient, **kwargs: Any) -> None:
        kwargs["transport"] = httpx2.MockTransport(_record)
        real_init(self_client, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", patched_init)
    return sent


def _version_json(
    version_id: str, *, loaders: list[str], game_versions: list[str]
) -> dict[str, object]:
    return {
        "id": version_id,
        "project_id": "PackProj",
        "version_number": version_id,
        "name": version_id,
        "game_versions": game_versions,
        "loaders": loaders,
        "date_published": "2026-01-01T00:00:00Z",
        "dependencies": [],
        "files": [
            {
                "url": _PACK_URL,
                "filename": "pack.mrpack",
                "size": 1024,
                "primary": True,
                "hashes": {"sha1": "0" * 40, "sha512": "0" * 128},
            }
        ],
    }


def _pack_version(
    env: _Env,
    pack: bytes,
    *,
    sha512: str | None = None,
    files: list[CatalogFile] | None = None,
) -> None:
    """Seed the modpack project ``a-pack`` with the version ``pack-v1``, whose
    ``.mrpack`` is ``pack`` on the fake CDN, unless ``files`` replace it."""

    env.catalog.seed_file(_PACK_URL, pack)
    pack_file = CatalogFile(
        url=_PACK_URL,
        filename="pack.mrpack",
        size=len(pack),
        sha512=hashlib.sha512(pack).hexdigest() if sha512 is None else sha512,
        primary=True,
    )
    env.catalog.seed_project(
        CatalogProject(
            project_id="PackProj",
            slug="a-pack",
            title="A Pack",
            description="",
            body="",
            author="someone",
            icon_url=None,
            downloads=0,
            categories=["fabric"],
            game_versions=["1.20.1"],
            loaders=["fabric"],
        ),
        [
            CatalogVersion(
                version_id="pack-v1",
                version_number="1.2.3",
                name="1.2.3",
                game_versions=["1.20.1"],
                loaders=["fabric"],
                files=[pack_file] if files is None else files,
                date_published="2026-01-01T00:00:00Z",
            )
        ],
    )


def test_the_search_asks_for_fabric_and_forge_modpacks_and_returns_the_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hit = {
        "project_id": "PackProj",
        "project_type": "modpack",
        "slug": "a-pack",
        "title": "A Pack",
        "description": "About a pack",
        "author": "someone",
        "icon_url": None,
        "downloads": 7,
        "categories": ["fabric"],
        "versions": ["1.20.1"],
    }
    sent = _modrinth(
        monkeypatch,
        lambda request: httpx2.Response(
            200, json={"hits": [hit], "total_hits": 31, "offset": 30, "limit": 10}
        ),
    )

    # The catalog the route assembles: the router over the real adapters.
    resp = _client(_env()).get(
        _SEARCH_URL, params={"q": "pack", "limit": 10, "offset": 30}
    )

    assert resp.status_code == 200, resp.text
    [request] = sent
    assert (request.url.host, request.url.path) == ("api.modrinth.com", "/v2/search")
    params = request.url.params
    assert json.loads(params["facets"]) == [
        ["project_type:modpack"],
        ["categories:fabric", "categories:forge"],
    ]
    assert (params["query"], params["limit"], params["offset"]) == ("pack", "10", "30")
    assert resp.json() == {
        "hits": [
            {
                "project_id": "PackProj",
                "slug": "a-pack",
                "title": "A Pack",
                "description": "About a pack",
                "author": "someone",
                "icon_url": None,
                "downloads": 7,
                "categories": ["fabric"],
                "latest_game_versions": ["1.20.1"],
            }
        ],
        "total_hits": 31,
        "offset": 30,
        "limit": 10,
    }


def test_the_project_route_returns_the_project_and_every_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = {
        "id": "PackProj",
        "slug": "a-pack",
        "title": "A Pack",
        "description": "About a pack",
        "body": "",
        "downloads": 7,
        "categories": ["fabric"],
        "game_versions": ["1.20.1", "1.21.1"],
        "loaders": ["fabric", "quilt"],
    }
    versions = [
        _version_json("v2", loaders=["quilt"], game_versions=["1.21.1"]),
        _version_json("v1", loaders=["fabric"], game_versions=["1.20.1"]),
    ]
    answers = {"/v2/project/a-pack": project, "/v2/project/a-pack/version": versions}
    sent = _modrinth(
        monkeypatch,
        lambda request: httpx2.Response(200, json=answers[request.url.path]),
    )

    resp = _client(_env()).get(f"{_PROJECT_URL}/a-pack")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["project"]["project_id"], body["project"]["title"]) == (
        "PackProj",
        "A Pack",
    )
    assert [
        (v["version_id"], v["loaders"], v["game_versions"]) for v in body["versions"]
    ] == [("v2", ["quilt"], ["1.21.1"]), ("v1", ["fabric"], ["1.20.1"])]
    # The versions are not narrowed to a loader or a game version.
    [listing] = [r for r in sent if r.url.path == "/v2/project/a-pack/version"]
    assert dict(listing.url.params) == {}


def test_the_catalog_route_creates_the_server_the_upload_of_its_pack_creates() -> None:
    files = [
        ("mods/a.jar", b"jar a", None),
        ("mods/b.jar", b"jar b", {"server": "unsupported"}),
        ("config/c.json", b"{}", None),
        ("resourcepacks/r.zip", b"rp", {"server": "unsupported"}),
    ]
    pack = _mrpack(
        _index(
            [
                _entry(path, data, environment=environment)
                for path, data, environment in files
            ]
        ),
        {"overrides/config/d.toml": b"d", "overrides/mods/e.jar": b"jar e"},
    )

    def seeded() -> _Env:
        env = _env()
        _known(env, b"jar a", project_id="proj-a")
        for path, data, _environment in files:
            env.catalog.seed_file(_url(path, data), data)
        return env

    uploaded = seeded()
    upload = _post(_client(uploaded), pack)
    picked = seeded()
    _pack_version(picked, pack)

    resp = _client(picked).post(_CATALOG_URL, json=_CATALOG_BODY)

    assert upload.status_code == 201, upload.text
    assert resp.status_code == 201, resp.text

    def server(body: dict[str, Any]) -> tuple[object, ...]:
        s = body["server"]
        return (s["name"], s["server_type"], s["mc_version"], s["game_port"])

    def rows(env: _Env) -> list[tuple[object, ...]]:
        return sorted(
            (
                row.rel_path,
                row.source,
                row.source_project_id,
                row.source_version_id,
                row.checksum_sha512,
                row.sha256,
                row.side,
                row.enabled,
            )
            for row in env.uow.plugins.by_id.values()
        )

    assert server(resp.json()) == server(upload.json())
    assert resp.json()["modpack"] == upload.json()["modpack"]
    assert rows(picked) == rows(uploaded)
    assert len(rows(picked)) == 3
    assert picked.file_store.files == uploaded.file_store.files
    assert picked.catalog.downloads == [_PACK_URL, *uploaded.catalog.downloads]


def test_a_pack_whose_sha512_is_not_the_catalogs_is_502_and_creates_nothing() -> None:
    env = _env()
    pack = _mrpack(_index([_served(env, "config/c.json", b"{}")]))
    _pack_version(env, pack, sha512=hashlib.sha512(b"another pack").hexdigest())

    resp = _client(env).post(_CATALOG_URL, json=_CATALOG_BODY)

    assert resp.status_code == 502
    assert resp.json()["reason"] == "checksum_mismatch"
    assert env.uow.servers.by_id == {}
    assert env.catalog.downloads == [_PACK_URL]


def test_a_version_with_no_mrpack_file_is_404() -> None:
    env = _env()
    url = "https://cdn.modrinth.com/data/PackProj/versions/pack-v1/bundle.zip"
    _pack_version(
        env,
        b"",
        files=[
            CatalogFile(
                url=url,
                filename="bundle.zip",
                size=1,
                sha512=hashlib.sha512(b"z").hexdigest(),
                primary=True,
            )
        ],
    )

    resp = _client(env).post(_CATALOG_URL, json=_CATALOG_BODY)

    assert resp.status_code == 404
    assert resp.json()["reason"] == "catalog_project_not_found"
    assert env.uow.servers.by_id == {}
    assert env.catalog.downloads == []


def test_a_pack_over_the_body_limit_stops_its_download_and_is_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap, chunk = 64 * 1024, 16 * 1024
    chunks_sent = 0

    class _Endless(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal chunks_sent
            while chunks_sent < 1000:
                chunks_sent += 1
                yield b"x" * chunk

    def _answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v2/project/a-pack/version":
            versions = [_version_json("pack-v1", loaders=["fabric"], game_versions=[])]
            return httpx2.Response(200, json=versions)
        # The CDN, reached at its pinned address under its own name.
        assert request.headers["host"] == "cdn.modrinth.com"
        return httpx2.Response(200, stream=_Endless())

    _modrinth(monkeypatch, _answer)
    env = _env(max_upload_bytes=cap)
    client = _client(env)
    # The creation over the catalog the route assembles: the router over the
    # real adapters.
    use_case = replace(env.use_case, catalog=get_catalog_provider())
    _shared_app.dependency_overrides[get_create_server_from_modpack] = lambda: use_case

    resp = client.post(_CATALOG_URL, json=_CATALOG_BODY)

    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"
    # Stopped once the bytes received passed the cap, not at the body's end.
    assert chunks_sent == cap // chunk + 1
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("filename", None),
        ("filename", 5),
        ("url", 5),
        ("url", None),
        ("url", [_PACK_URL]),
        ("url", _PACK_URL + "\ud800"),
    ],
    ids=[
        "filename-null",
        "filename-number",
        "url-number",
        "url-null",
        "url-list",
        "url-lone-surrogate",
    ],
)
def test_a_malformed_version_file_is_502_and_fetches_nothing(
    monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    version: dict[str, Any] = _version_json(
        "pack-v1", loaders=["fabric"], game_versions=[]
    )
    version["files"][0][field] = value
    # A lone surrogate goes on the wire escaped, as ``\ud800``.
    answer = json.dumps([version]).encode()
    sent = _modrinth(monkeypatch, lambda request: httpx2.Response(200, content=answer))
    env = _env()
    client = _client(env)
    use_case = replace(env.use_case, catalog=get_catalog_provider())
    _shared_app.dependency_overrides[get_create_server_from_modpack] = lambda: use_case

    resp = client.post(_CATALOG_URL, json=_CATALOG_BODY)

    assert resp.status_code == 502
    assert resp.json()["reason"] == "catalog_upstream_failed"
    assert [request.url.path for request in sent] == ["/v2/project/a-pack/version"]
    assert env.uow.servers.by_id == {}


@pytest.mark.parametrize(
    "url",
    [f"{_SEARCH_URL}?q={'a' * 257}", f"{_PROJECT_URL}/{'a' * 65}"],
    ids=["search-query", "project-id"],
)
def test_a_query_or_project_id_over_its_cap_is_422_before_modrinth_is_asked(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    sent = _modrinth(monkeypatch, lambda request: httpx2.Response(500))

    resp = _client(_env()).get(url)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert sent == []


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("GET", _SEARCH_URL, None),
        ("GET", f"{_PROJECT_URL}/a-pack", None),
        ("POST", _CATALOG_URL, _CATALOG_BODY),
    ],
    ids=["search", "project", "create"],
)
def test_a_member_without_server_create_is_403_on_each_catalog_route(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    url: str,
    body: dict[str, str] | None,
) -> None:
    sent = _modrinth(monkeypatch, lambda request: httpx2.Response(500))
    env = _env()
    pack = _mrpack(_index())
    _pack_version(env, pack)

    resp = _client(env, allow=False).request(method, url, json=body)

    assert resp.status_code == 403
    assert sent == []
    assert env.catalog.downloads == []
    assert env.uow.servers.by_id == {}
