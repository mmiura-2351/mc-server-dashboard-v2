"""Endpoint tests for creating a server from an uploaded ``.mrpack`` (#4987).

Each request runs the real :class:`CreateServerFromModpack` over in-memory
fakes: the catalog, the CDN, the plugin cache, the file store and the unit of
work. No test reaches Modrinth or its CDN.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import uuid
import zipfile
from dataclasses import dataclass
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
    get_archive_upload_admission,
    get_catalog_provider,
    get_create_server,
    get_create_server_from_modpack,
    get_current_user,
    get_membership_visibility,
    get_permission_checker,
    get_servers_file_store,
)
from mc_server_dashboard_api.servers.application import modpack
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.files import MAX_EDIT_BYTES
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.modpack import (
    CreateServerFromModpack,
)
from mc_server_dashboard_api.servers.application.mrpack import MAX_DOWNLOAD_URL_CHARS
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


# --- Done when 1, 15: the server and the answer ----------------------------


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


# --- Done when 2, 14: what the working set holds ---------------------------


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


# --- Done when 3 to 6: rows and files --------------------------------------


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


# --- Done when 7 to 13: refusals that leave no server ----------------------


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


# --- Done when 16 to 20: the door ------------------------------------------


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


@pytest.mark.parametrize("source", ["override", "download"])
def test_a_root_server_properties_over_4_mib_is_413_and_creates_nothing(
    source: str,
) -> None:
    env = _env()
    properties = b"#" * (MAX_EDIT_BYTES + 1)
    if source == "override":
        pack = _mrpack(_index(), {"overrides/server.properties": properties})
    else:
        # Declared as one byte, so only the bytes received can refuse it.
        entry = _served(env, "server.properties", properties, fileSize=1)
        pack = _mrpack(_index([entry]))

    resp = _post(_client(env), pack)

    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"
    assert env.uow.servers.by_id == {}


# --- Done when 21: the plugin-cache GC's hour ------------------------------


@pytest.mark.parametrize("named_by_a_row", [False, True])
def test_a_jar_already_in_the_cache_is_written_to_it_again(
    named_by_a_row: bool,
) -> None:
    env = _env()
    jar = b"cached jar"
    sha256 = _sha256(jar)
    env.cache.blobs[sha256] = jar
    env.cache.modified_at[sha256] = _NOW - dt.timedelta(minutes=59)
    if named_by_a_row:
        # The download cache serves a jar another server's row names.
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
                checksum_sha512=hashlib.sha512(jar).hexdigest(),
                sha256=sha256,
                size_bytes=len(jar),
                enabled=True,
                installed_by=None,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
    pack = _mrpack(_index([_served(env, "mods/cached.jar", jar)]))

    resp = _post(_client(env), pack)

    assert resp.status_code == 201, resp.text
    assert env.cache.modified_at[sha256] == _NOW
    assert env.catalog.downloads == (
        [] if named_by_a_row else [_url("mods/cached.jar", jar)]
    )
