"""Endpoint tests for the plugin routes (issue #1163).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies:

- the two-layer gate per route (non-member -> 404, member-without-permission ->
  403, authorized member -> 2xx);
- domain-error -> HTTP-code mapping (server_unsettled 409, file_too_large 413,
  checksum_mismatch 502, etc.);
- correct status codes for each plugin endpoint.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import random
import uuid
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, cast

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
    get_apply_plugin_resolution,
    get_audit_recorder,
    get_catalog_provider,
    get_check_plugin_update,
    get_check_updates,
    get_current_user,
    get_download_client_modpack,
    get_get_plugin,
    get_install_from_catalog,
    get_install_plugin,
    get_list_client_mods,
    get_list_plugin_dependencies,
    get_list_plugins,
    get_membership_visibility,
    get_permission_checker,
    get_plugin_and_pack_upload_admission,
    get_remove_plugin,
    get_set_plugin_side,
    get_toggle_plugin,
    get_update_plugin,
    get_validate_plugin_set,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.plugin_cache_store import (
    ObjectPluginCacheStore,
)
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.catalog import (
    CheckPluginUpdate,
    CheckUpdates,
    InstallFromCatalog,
    PluginDependencyInfo,
    PluginUpdateInfo,
    UpdatePlugin,
)
from mc_server_dashboard_api.servers.application.client_modpack_zip import (
    stream_client_modpack,
)
from mc_server_dashboard_api.servers.application.plugin_resolution import (
    ApplyPluginResolution,
    ResolutionPlan,
)
from mc_server_dashboard_api.servers.application.plugin_validation import (
    McMismatch,
    MissingCatalogDependency,
    MissingDependency,
    PluginValidation,
)
from mc_server_dashboard_api.servers.application.plugins import (
    InstallPlugin,
    SetPluginSide,
    TogglePlugin,
    ValidatePluginSet,
)
from mc_server_dashboard_api.servers.domain.catalog_provider import (
    CatalogFile,
    CatalogProject,
    CatalogVersion,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CatalogChecksumMismatchError,
    FileTooLargeError,
    InvalidFilePathError,
    InvalidPluginSideError,
    LifecycleLockLostError,
    PluginAlreadyExistsError,
    PluginCacheStorageUnavailableError,
    PluginNotFoundError,
    PortAlreadyTakenError,
    PortRangeExhaustedError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    ServerPartlyDeletedError,
    UnsupportedPluginServerTypeError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore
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
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    RelPath,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.identity.fakes import make_user
from tests.servers.fakes import (
    FakeCatalogProvider,
    FakeClock,
    FakeFileStore,
    FakePluginCacheStore,
    FakeUnitOfWork,
)
from tests.servers.streamed_upload import multipart_from, traced_peak
from tests.servers.test_plugin_manifest import _issue_5020_jars
from tests.servers.upload_display_names import (
    accepted_display_names,
    refused_display_names,
)
from tests.servers.upload_filenames import (
    accepted_filenames,
    post_raw_upload,
    refused_filenames,
)
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.test_http_body_limit import _request

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


def _plugin(
    *,
    server_id: uuid.UUID | None = None,
    plugin_id: uuid.UUID | None = None,
    side: str = "both",
) -> ServerPlugin:
    return ServerPlugin(
        id=PluginId(plugin_id or uuid.uuid4()),
        server_id=ServerId(server_id or uuid.uuid4()),
        rel_path="plugins/test.jar",
        filename="test.jar",
        display_name="Test Plugin",
        description="A test plugin",
        loader_type=LoaderType.PLUGIN,
        source=PluginSource.LOCAL,
        source_project_id=None,
        source_version_id=None,
        version_number=None,
        checksum_sha512="abc123",
        sha256="def456",
        size_bytes=1024,
        enabled=True,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        side=side,  # type: ignore[arg-type]
    )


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


class _FakeInstall:
    """Fake :class:`InstallPlugin`, carrying its exact call signature (#2522)."""

    def __init__(self, *, result: object = None, error: Exception | None = None):
        self._result = result
        self._error = error
        self.calls: list[dict[str, object]] = []

    async def __call__(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        filename: str,
        display_name: str,
        content: BinaryIO,
        installed_by: uuid.UUID | None = None,
    ) -> object:
        self.calls.append(
            {
                "community_id": community_id,
                "server_id": server_id,
                "filename": filename,
                "display_name": display_name,
                "content": content,
                "installed_by": installed_by,
            }
        )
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
    list_: _FakeUseCase | None = None,
    get: _FakeUseCase | None = None,
    install: _FakeInstall | None = None,
    remove: _FakeUseCase | None = None,
    toggle: _FakeUseCase | None = None,
    check_updates: _FakeUseCase | None = None,
    check_plugin_update: _FakeUseCase | None = None,
    update: _FakeUseCase | None = None,
    list_deps: _FakeUseCase | None = None,
    validate: _FakeUseCase | None = None,
    set_side: _FakeUseCase | None = None,
    list_client: _FakeUseCase | None = None,
    download_modpack: _FakeUseCase | None = None,
    resolve_apply: _FakeUseCase | None = None,
    recorder: RecordingAuditRecorder | None = None,
) -> object:
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    if list_ is not None:
        app.dependency_overrides[get_list_plugins] = lambda: list_
    if get is not None:
        app.dependency_overrides[get_get_plugin] = lambda: get
    if install is not None:
        app.dependency_overrides[get_install_plugin] = lambda: install
    if remove is not None:
        app.dependency_overrides[get_remove_plugin] = lambda: remove
    if toggle is not None:
        app.dependency_overrides[get_toggle_plugin] = lambda: toggle
    if check_updates is not None:
        app.dependency_overrides[get_check_updates] = lambda: check_updates
    if check_plugin_update is not None:
        app.dependency_overrides[get_check_plugin_update] = lambda: check_plugin_update
    if update is not None:
        app.dependency_overrides[get_update_plugin] = lambda: update
    if list_deps is not None:
        app.dependency_overrides[get_list_plugin_dependencies] = lambda: list_deps
    if validate is not None:
        app.dependency_overrides[get_validate_plugin_set] = lambda: validate
    if set_side is not None:
        app.dependency_overrides[get_set_plugin_side] = lambda: set_side
    if list_client is not None:
        app.dependency_overrides[get_list_client_mods] = lambda: list_client
    if download_modpack is not None:
        app.dependency_overrides[get_download_client_modpack] = lambda: download_modpack
    if resolve_apply is not None:
        app.dependency_overrides[get_apply_plugin_resolution] = lambda: resolve_apply
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return app


def _url(community: uuid.UUID, server: uuid.UUID, suffix: str = "") -> str:
    return f"/api/communities/{community}/servers/{server}/plugins{suffix}"


# --- two-layer gate --------------------------------------------------------


def test_non_member_gets_404_on_list() -> None:
    app = _app(member=False, allow=True, list_=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_install() -> None:
    app = _app(member=True, allow=False, install=_FakeInstall())
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 403


def test_member_without_permission_gets_403_on_remove() -> None:
    app = _app(member=True, allow=False, remove=_FakeUseCase())
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 403


# --- list plugins ----------------------------------------------------------


def test_list_plugins_returns_200() -> None:
    p = _plugin()
    app = _app(member=True, allow=True, list_=_FakeUseCase(result=[p]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["plugins"]) == 1
    assert body["plugins"][0]["filename"] == "test.jar"


def test_list_plugins_server_not_found_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        list_=_FakeUseCase(error=ServerNotFoundError("x")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 404


# --- get plugin ------------------------------------------------------------


def test_get_plugin_returns_200() -> None:
    p = _plugin()
    app = _app(member=True, allow=True, get=_FakeUseCase(result=p))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), f"/{p.id.value}"))
    assert resp.status_code == 200
    assert resp.json()["filename"] == "test.jar"


def test_get_plugin_not_found_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        get=_FakeUseCase(error=PluginNotFoundError("x")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 404


# --- install plugin --------------------------------------------------------


def test_install_plugin_returns_201() -> None:
    p = _plugin()
    app = _app(member=True, allow=True, install=_FakeInstall(result=p))
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test Plugin"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 201
    assert resp.json()["filename"] == "test.jar"


def test_install_plugin_unsettled_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_install_plugin_too_large_is_413() -> None:
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=FileTooLargeError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"


def test_install_plugin_already_exists_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=PluginAlreadyExistsError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "plugin_already_exists"


def test_install_plugin_bedrock_window_exhausted_is_503() -> None:
    # A Geyser install that found no free Bedrock UDP port (issue #1541).
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=PortRangeExhaustedError("19132-19231")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Geyser"},
        files={"file": ("geyser.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "bedrock_port_range_exhausted"


def test_install_plugin_bedrock_port_race_is_409() -> None:
    # The UNIQUE(bedrock_port) backstop on a concurrent allocation, translated
    # by the adapter to the typed domain error (issue #1541).
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=PortAlreadyTakenError("uq_server_bedrock_port")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Geyser"},
        files={"file": ("geyser.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "bedrock_port_taken"


# The display name is shown in the plugin list, so an install refuses one the
# resource-pack upload refuses: a control character, a lone surrogate, blank, or
# over 200 characters (issue #3957).


@pytest.mark.parametrize(("display_name", "charset"), refused_display_names())
def test_install_plugin_refuses_a_display_name(
    display_name: bytes, charset: str | None
) -> None:
    install = _FakeInstall(result=_plugin())
    app = _app(member=True, allow=True, install=install)
    resp = post_raw_upload(
        _client(app),
        _url(uuid.uuid4(), uuid.uuid4()),
        b'"test.jar"',
        fields={"display_name": display_name},
        charset=charset,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_display_name"
    assert install.calls == []


@pytest.mark.parametrize(("display_name", "stored"), accepted_display_names())
def test_install_plugin_stores_a_display_name_stripped(
    display_name: str, stored: str
) -> None:
    install = _FakeInstall(result=_plugin())
    app = _app(member=True, allow=True, install=install)
    resp = post_raw_upload(
        _client(app),
        _url(uuid.uuid4(), uuid.uuid4()),
        b'"test.jar"',
        fields={"display_name": display_name.encode()},
    )
    assert resp.status_code == 201
    assert [call["display_name"] for call in install.calls] == [stored]


def test_install_plugin_names_the_filename_before_the_display_name() -> None:
    # The Web UI sends the file's name, less ``.jar``, as the display name, so a
    # file name both rules refuse is answered as the file name the user can fix.
    install = _FakeInstall(result=_plugin())
    app = _app(member=True, allow=True, install=install)
    resp = post_raw_upload(
        _client(app),
        _url(uuid.uuid4(), uuid.uuid4()),
        b'"a\nb.jar"',
        fields={"display_name": b"a\nb"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_filename"


# The jar's name becomes a file name in the server's content directory, so an
# install refuses one no file can carry, as the resource-pack upload does (issue
# #3922). Disabling the plugin renames its file ``<name>.disabled``, which must
# fit ``NAME_MAX`` too, so a jar's name is at most 246 bytes (issue #3988).


@pytest.mark.parametrize(
    ("filename", "charset"), refused_filenames(".jar", max_bytes=246)
)
def test_install_plugin_refuses_an_unsafe_filename(
    filename: bytes, charset: str | None
) -> None:
    install = _FakeInstall(result=_plugin())
    app = _app(member=True, allow=True, install=install)
    resp = post_raw_upload(
        _client(app),
        _url(uuid.uuid4(), uuid.uuid4()),
        filename,
        fields={"display_name": b"Test"},
        charset=charset,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_filename"
    assert install.calls == []


@pytest.mark.parametrize("filename", accepted_filenames(".jar", max_bytes=246))
def test_install_plugin_accepts_a_unicode_filename(filename: str) -> None:
    install = _FakeInstall(result=_plugin())
    app = _app(member=True, allow=True, install=install)
    resp = post_raw_upload(
        _client(app),
        _url(uuid.uuid4(), uuid.uuid4()),
        f'"{filename}"'.encode(),
        fields={"display_name": b"Test"},
    )
    assert resp.status_code == 201
    assert [call["filename"] for call in install.calls] == [filename]


def test_install_while_every_plugin_and_pack_slot_is_held_is_503_upload_busy() -> None:
    # The plugin and resource-pack uploads read their zips on the
    # archive-validation pool, so they admit only a few at a time between them
    # and refuse the rest at once (issue #3917).
    install = _FakeInstall(result=_plugin())
    admission = ArchiveUploadAdmission(limit=1)
    app = _app(member=True, allow=True, install=install)
    cast(FastAPI, app).dependency_overrides[get_plugin_and_pack_upload_admission] = (
        lambda: admission
    )

    with admission.slot():
        resp = _client(app).post(
            _url(uuid.uuid4(), uuid.uuid4()),
            data={"display_name": "Test"},
            files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
        )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "upload_busy"
    assert install.calls == []


# --- remove plugin ---------------------------------------------------------


def test_remove_plugin_returns_204() -> None:
    app = _app(member=True, allow=True, remove=_FakeUseCase())
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 204


def test_remove_plugin_not_found_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        remove=_FakeUseCase(error=PluginNotFoundError("x")),
    )
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 404


# --- enable plugin ---------------------------------------------------------


def test_enable_plugin_returns_200() -> None:
    p = _plugin()
    app = _app(member=True, allow=True, toggle=_FakeUseCase(result=p))
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{p.id.value}/enable"))
    assert resp.status_code == 200
    assert resp.json()["enabled"] is True


def test_enable_plugin_unsettled_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        toggle=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/enable"))
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


# --- disable plugin --------------------------------------------------------


def test_disable_plugin_returns_200() -> None:
    p = _plugin(plugin_id=uuid.uuid4())
    p.enabled = False
    app = _app(member=True, allow=True, toggle=_FakeUseCase(result=p))
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{p.id.value}/disable"))
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


def test_disable_plugin_unsettled_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        toggle=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/disable"))
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


@pytest.mark.parametrize(
    ("route", "operation"),
    [
        ("install", ops.PLUGIN_INSTALL),
        ("resolve-apply", ops.PLUGIN_RESOLVE),
        ("update", ops.PLUGIN_UPDATE),
        ("remove", ops.PLUGIN_REMOVE),
        ("enable", ops.PLUGIN_ENABLE),
        ("disable", ops.PLUGIN_DISABLE),
        ("side", ops.PLUGIN_SET_SIDE),
    ],
)
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerAssignedError, "server_assigned"),
        (ServerPartlyDeletedError, "deletion_incomplete"),
    ],
)
def test_a_held_or_partly_deleted_server_is_409_and_denied(
    route: str, operation: str, error: type[Exception], reason: str
) -> None:
    # At rest, but the stop still holds its Worker for the final snapshot, which
    # would publish over the plugin change (issue #3998); or its delete got past
    # its prune (issue #4813). Both are audited as refusals (issue #5031).
    recorder = RecordingAuditRecorder()
    raised = error("x")
    fake = _FakeUseCase(error=raised)
    overrides: dict[str, dict[str, Any]] = {
        "install": {"install": _FakeInstall(error=raised)},
        "resolve-apply": {"resolve_apply": fake},
        "update": {"update": fake},
        "remove": {"remove": fake},
        "enable": {"toggle": fake},
        "disable": {"toggle": fake},
        "side": {"set_side": fake},
    }
    app = _app(member=True, allow=True, recorder=recorder, **overrides[route])
    client = _client(app)
    base = _url(uuid.uuid4(), uuid.uuid4())
    pid = uuid.uuid4()
    if route == "install":
        resp = client.post(
            base,
            data={"display_name": "Test"},
            files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
        )
    elif route == "resolve-apply":
        resp = client.post(f"{base}/resolve/apply")
    elif route == "update":
        resp = client.post(f"{base}/{pid}/update", json={"version_id": "v1"})
    elif route == "remove":
        resp = client.delete(f"{base}/{pid}")
    elif route == "side":
        resp = client.post(f"{base}/{pid}/side", json={"side": "client"})
    else:
        resp = client.post(f"{base}/{pid}/{route}")

    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.DENIED


# --- check updates (batch) ------------------------------------------------


def test_check_updates_returns_200() -> None:
    p = _plugin()
    info = PluginUpdateInfo(plugin=p, latest_version=None)
    app = _app(member=True, allow=True, check_updates=_FakeUseCase(result=[info]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/updates"))
    assert resp.status_code == 200
    assert len(resp.json()["updates"]) == 1


def test_check_updates_upstream_failure_is_502() -> None:
    # A failed Modrinth lookup answered 200 with no update on every row, so the
    # documented 502 was never sent (#4860).
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        Server(
            id=ServerId(server_id),
            community_id=ServersCommunityId(community_id),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.FABRIC,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    uow.plugins.seed(
        replace(
            _plugin(server_id=server_id),
            source=PluginSource.MODRINTH,
            source_project_id="P7dR8mSH",
            source_version_id="ver-1",
        )
    )
    app = _app(member=True, allow=True)
    app.dependency_overrides[get_check_updates] = lambda: CheckUpdates(  # type: ignore[attr-defined]
        uow=uow, catalog=FakeCatalogProvider(unavailable=True)
    )

    resp = _client(app).get(_url(community_id, server_id, "/updates"))

    assert resp.status_code == 502
    assert resp.json()["reason"] == "catalog_upstream_failed"


# --- check single plugin update -------------------------------------------


def test_check_plugin_update_returns_200() -> None:
    p = _plugin()
    info = PluginUpdateInfo(plugin=p, latest_version=None)
    app = _app(member=True, allow=True, check_plugin_update=_FakeUseCase(result=info))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), f"/{p.id.value}/updates"))
    assert resp.status_code == 200
    assert resp.json()["latest_version"] is None


def test_check_plugin_update_shows_a_gone_project_with_no_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A project the catalog no longer finds answered 500 here, while the batch
    # check shows its plugin with no update (#5058).
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        Server(
            id=ServerId(server_id),
            community_id=ServersCommunityId(community_id),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.FABRIC,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    p = replace(
        _plugin(server_id=server_id),
        source=PluginSource.MODRINTH,
        source_project_id="proj-gone",
        source_version_id="ver-1",
    )
    uow.plugins.seed(p)
    app = _app(member=True, allow=True)
    app.dependency_overrides[get_check_plugin_update] = lambda: CheckPluginUpdate(  # type: ignore[attr-defined]
        uow=uow, catalog=get_catalog_provider()
    )
    client = _client(app)
    sent: list[str] = []

    def _upstream(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        return httpx2.Response(404)

    real_init = httpx2.AsyncClient.__init__

    def _mock_init(self: httpx2.AsyncClient, **kwargs: Any) -> None:
        real_init(self, transport=httpx2.MockTransport(_upstream), **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", _mock_init)

    resp = client.get(_url(community_id, server_id, f"/{p.id.value}/updates"))

    assert sent == ["/v2/project/proj-gone/version"]
    assert resp.status_code == 200
    assert resp.json()["latest_version"] is None


@pytest.mark.parametrize("size", ["big", True, -1], ids=["string", "bool", "negative"])
def test_check_plugin_update_with_a_malformed_file_size_is_502(
    monkeypatch: pytest.MonkeyPatch, size: object
) -> None:
    # A version file's size that is not a non-negative integer is a malformed
    # answer, as a malformed url is (#5098). A string answered 500 here.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        Server(
            id=ServerId(server_id),
            community_id=ServersCommunityId(community_id),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.FABRIC,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    p = replace(
        _plugin(server_id=server_id),
        source=PluginSource.MODRINTH,
        source_project_id="proj-1",
        source_version_id="ver-1",
    )
    uow.plugins.seed(p)
    app = _app(member=True, allow=True)
    app.dependency_overrides[get_check_plugin_update] = lambda: CheckPluginUpdate(  # type: ignore[attr-defined]
        uow=uow, catalog=get_catalog_provider()
    )
    client = _client(app)
    version = {
        "id": "ver-2",
        "files": [
            {
                "url": "https://cdn.modrinth.com/data/proj-1/versions/ver-2/p.jar",
                "filename": "p.jar",
                "size": size,
                "hashes": {"sha512": "a" * 128},
                "primary": True,
            }
        ],
    }
    real_init = httpx2.AsyncClient.__init__

    def _mock_init(self: httpx2.AsyncClient, **kwargs: Any) -> None:
        transport = httpx2.MockTransport(lambda r: httpx2.Response(200, json=[version]))
        real_init(self, transport=transport, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", _mock_init)

    resp = client.get(_url(community_id, server_id, f"/{p.id.value}/updates"))

    assert resp.status_code == 502
    assert resp.json()["reason"] == "catalog_upstream_failed"


# --- update plugin ---------------------------------------------------------


def test_update_plugin_returns_200() -> None:
    p = _plugin()
    app = _app(member=True, allow=True, update=_FakeUseCase(result=p))
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{p.id.value}/update"),
        json={"version_id": "v1"},
    )
    assert resp.status_code == 200
    assert resp.json()["filename"] == "test.jar"


def test_update_plugin_unsettled_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/update"),
        json={"version_id": "v1"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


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
def test_update_plugin_refused_path_is_422(
    error: InvalidFilePathError, reason: str
) -> None:
    app = _app(member=True, allow=True, update=_FakeUseCase(error=error))
    resp = _client(app).post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/update"),
        json={"version_id": "v1"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == reason


def test_update_plugin_checksum_mismatch_is_502() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=CatalogChecksumMismatchError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/update"),
        json={"version_id": "v1"},
    )
    assert resp.status_code == 502
    assert resp.json()["reason"] == "checksum_mismatch"


# --- list dependencies ----------------------------------------------------


def test_list_dependencies_returns_200() -> None:
    dep = PluginDependencyInfo(
        project_id="proj-1",
        version_id="ver-1",
        dependency_type="required",
        project_title="Fabric API",
        project_slug="fabric-api",
        installed=True,
    )
    app = _app(member=True, allow=True, list_deps=_FakeUseCase(result=[dep]))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/dependencies"))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["dependencies"]) == 1
    assert body["dependencies"][0]["project_id"] == "proj-1"


# --- validate plugin set (issue #1307) -------------------------------------


def test_validate_plugins_returns_200_with_findings() -> None:
    validation = PluginValidation(
        missing_deps=[
            MissingDependency(
                mod_id="sodium", depends_on="fabric-api", version_range=">=0.90.0"
            )
        ],
        mc_mismatch=[
            McMismatch(
                mod_id="sodium",
                mod_mc_versions=["1.20.4"],
                server_mc_version="1.21",
            )
        ],
    )
    app = _app(member=True, allow=True, validate=_FakeUseCase(result=validation))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/validate"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["missing_deps"][0]["depends_on"] == "fabric-api"
    assert body["mc_mismatch"][0]["server_mc_version"] == "1.21"
    assert body["conflicts"] == []
    assert body["version_unsatisfied"] == []


@pytest.mark.parametrize("name", ["d-long-dependency-id", "e-long-range"])
async def test_the_checklist_of_a_jar_with_a_2_mib_dependency_is_under_64_kib(
    name: str,
) -> None:
    # The jar's one dependency carried a 2 MiB id or range, which its missing-
    # dependency finding repeated (issue #5020).
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        Server(
            id=ServerId(server_id),
            community_id=ServersCommunityId(community_id),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.FABRIC,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    [jar] = _issue_5020_jars(name)
    await InstallPlugin(
        uow=uow,
        file_store=FakeFileStore(),
        cache=FakePluginCacheStore(),
        clock=FakeClock(_NOW),
    )(
        community_id=ServersCommunityId(community_id),
        server_id=ServerId(server_id),
        filename=f"{name}.jar",
        display_name="probe",
        content=io.BytesIO(jar),
    )
    app = _app(member=True, allow=True)
    app.dependency_overrides[get_validate_plugin_set] = lambda: ValidatePluginSet(  # type: ignore[attr-defined]
        uow=uow
    )

    resp = _client(app).get(_url(community_id, server_id, "/validate"))

    assert resp.status_code == 200
    assert len(resp.content) < 64 * 1024


def test_validate_plugins_surfaces_missing_catalog_deps() -> None:
    validation = PluginValidation(
        missing_catalog_deps=[
            MissingCatalogDependency(
                mod_id="roughlyenoughitems",
                project_id="lhGA9TYQ",
                slug="architectury-api",
                title="Architectury",
            )
        ],
    )
    app = _app(member=True, allow=True, validate=_FakeUseCase(result=validation))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/validate"))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["missing_catalog_deps"]) == 1
    finding = body["missing_catalog_deps"][0]
    assert finding["mod_id"] == "roughlyenoughitems"
    assert finding["project_id"] == "lhGA9TYQ"
    assert finding["slug"] == "architectury-api"
    assert finding["title"] == "Architectury"


def test_validate_plugins_empty_is_200() -> None:
    app = _app(
        member=True, allow=True, validate=_FakeUseCase(result=PluginValidation())
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/validate"))
    assert resp.status_code == 200
    assert resp.json()["missing_deps"] == []


def test_validate_plugins_non_member_is_404() -> None:
    app = _app(
        member=False, allow=True, validate=_FakeUseCase(result=PluginValidation())
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/validate"))
    assert resp.status_code == 404


def test_validate_plugins_unsupported_server_type_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        validate=_FakeUseCase(error=UnsupportedPluginServerTypeError("vanilla")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/validate"))
    assert resp.status_code == 422


# --- side override (issue #1308) -------------------------------------------


def test_set_side_authorized_returns_plugin() -> None:
    pid = uuid.uuid4()
    p = _plugin(plugin_id=pid, side="both")
    app = _app(member=True, allow=True, set_side=_FakeUseCase(result=p))
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{pid}/side"), json={"side": "both"}
    )
    assert resp.status_code == 200
    assert resp.json()["side"] == "both"


def test_set_side_invalid_value_is_422() -> None:
    pid = uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        set_side=_FakeUseCase(error=InvalidPluginSideError("bogus")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{pid}/side"), json={"side": "bogus"}
    )
    assert resp.status_code == 422


def test_set_side_unsettled_is_409() -> None:
    pid = uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        set_side=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{pid}/side"), json={"side": "client"}
    )
    assert resp.status_code == 409


def test_set_side_already_exists_is_409() -> None:
    pid = uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        set_side=_FakeUseCase(error=PluginAlreadyExistsError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{pid}/side"), json={"side": "client"}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "plugin_already_exists"


def test_set_side_non_member_is_404() -> None:
    pid = uuid.uuid4()
    app = _app(member=False, allow=True, set_side=_FakeUseCase(result=_plugin()))
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{pid}/side"), json={"side": "both"}
    )
    assert resp.status_code == 404


def test_set_side_member_without_permission_is_403() -> None:
    pid = uuid.uuid4()
    app = _app(member=True, allow=False, set_side=_FakeUseCase(result=_plugin()))
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{pid}/side"), json={"side": "both"}
    )
    assert resp.status_code == 403


# --- client modpack (issue #1308) ------------------------------------------


def _client_url(community: uuid.UUID, server: uuid.UUID, suffix: str = "") -> str:
    return f"/api/communities/{community}/servers/{server}/client-mods{suffix}"


def test_list_client_mods_returns_plugins() -> None:
    p = _plugin(side="client")
    app = _app(member=True, allow=True, list_client=_FakeUseCase(result=[p]))
    client = _client(app)
    resp = client.get(_client_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["plugins"]) == 1
    assert body["plugins"][0]["side"] == "client"


def test_list_client_mods_non_member_is_404() -> None:
    app = _app(member=False, allow=True, list_client=_FakeUseCase(result=[]))
    client = _client(app)
    resp = client.get(_client_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 404


def test_download_client_modpack_streams_zip() -> None:
    async def _stream() -> object:
        yield b"PK\x03\x04fake-zip"

    app = _app(
        member=True,
        allow=True,
        download_modpack=_FakeUseCase(result=_stream()),
    )
    client = _client(app)
    resp = client.get(_client_url(uuid.uuid4(), uuid.uuid4(), "/download"))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert b"fake-zip" in resp.content


def test_download_client_modpack_declares_no_store() -> None:
    # Pinned at the route, not at a transport, so a future auth change cannot
    # silently drop the header (issue #2491). Bearer is the only credential this
    # route accepts (``require_permission``), so one is full coverage.
    async def _stream() -> object:
        yield b"PK\x03\x04fake-zip"

    app = _app(
        member=True,
        allow=True,
        download_modpack=_FakeUseCase(result=_stream()),
    )
    client = _client(app)
    resp = client.get(_client_url(uuid.uuid4(), uuid.uuid4(), "/download"))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


def test_download_client_modpack_member_without_permission_is_403() -> None:
    async def _stream() -> object:
        yield b""

    app = _app(
        member=True,
        allow=False,
        download_modpack=_FakeUseCase(result=_stream()),
    )
    client = _client(app)
    resp = client.get(_client_url(uuid.uuid4(), uuid.uuid4(), "/download"))
    assert resp.status_code == 403


# --- the HEAD probe (issue #2560) ------------------------------------------
#
# A resumable-download client asks HEAD first, before committing to a transfer.
# The route registered GET-only, so that probe used to get a 405. Bearer is the
# only credential this route accepts (``require_permission``), so one is full
# coverage — like the no-store section above.

# The headers the GET declares (content-length / accept-ranges / etag are absent:
# the zip is built on the fly from a variable jar set, so its size is not known
# ahead of the stream and the route offers neither a length nor resumption).
_MODPACK_HEADERS_PRESENT = ("content-type", "content-disposition", "cache-control")
_MODPACK_HEADERS_ABSENT = ("content-length", "accept-ranges", "etag")


def test_download_client_modpack_head_answers_the_gets_headers() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    url = _client_url(community, server, "/download")

    async def _served_stream() -> object:
        yield b"PK\x03\x04fake-zip"

    served = _client(
        _app(
            member=True,
            allow=True,
            download_modpack=_FakeUseCase(result=_served_stream()),
        )
    ).get(url)

    async def _probe_stream() -> object:
        yield b"PK\x03\x04fake-zip"

    probed = _client(
        _app(
            member=True,
            allow=True,
            download_modpack=_FakeUseCase(result=_probe_stream()),
        )
    ).head(url)

    assert probed.status_code == served.status_code == 200
    # A HEAD carries the GET's headers and none of its bytes.
    assert probed.content == b""
    for name in _MODPACK_HEADERS_PRESENT:
        assert probed.headers[name] == served.headers[name], name
    # The non-vacuous parity form (issue #2560): assert the header is absent on
    # both sides, rather than comparing two ``.get()`` calls that both return None.
    for name in _MODPACK_HEADERS_ABSENT:
        assert name not in probed.headers, name
        assert name not in served.headers, name


def test_download_client_modpack_head_does_not_open_the_stream() -> None:
    # The load-bearing half of the probe (issue #2560): the headers are static, so
    # the point is to answer them without building the zip. The modpack generator
    # is obtained to decide the status, but a probe must never iterate it — that is
    # what pulls each jar from the content-addressed cache. Moving the probe past
    # the ``StreamingResponse`` reddens this: Starlette would then iterate the real
    # stream on the HEAD.
    opened = False

    async def _stream() -> object:
        nonlocal opened
        opened = True
        yield b"PK\x03\x04fake-zip"

    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download_modpack=_FakeUseCase(result=_stream()))
    resp = _client(app).head(_client_url(community, server, "/download"))

    assert resp.status_code == 200
    assert resp.content == b""
    assert opened is False


@pytest.mark.parametrize(
    ("member", "allow", "error", "expected"),
    [
        (True, True, None, 200),
        (False, True, None, 404),
        (True, False, None, 403),
        (True, True, ServerNotFoundError("x"), 404),
        (True, True, UnsupportedPluginServerTypeError("x"), 422),
    ],
)
def test_download_client_modpack_head_is_answered_exactly_like_the_get(
    member: bool, allow: bool, error: Exception | None, expected: int
) -> None:
    # A HEAD that skipped or weakened the gate would be a security defect, not a
    # convenience gap: it must be refused exactly where the download is.
    community, server = uuid.uuid4(), uuid.uuid4()
    url = _client_url(community, server, "/download")

    def _make() -> _FakeUseCase:
        if error is not None:
            return _FakeUseCase(error=error)

        async def _stream() -> object:
            yield b"zip"

        return _FakeUseCase(result=_stream())

    probed = _client(_app(member=member, allow=allow, download_modpack=_make())).head(
        url
    )
    served = _client(_app(member=member, allow=allow, download_modpack=_make())).get(
        url
    )

    assert probed.status_code == served.status_code == expected


# --- audit target_type correctness (issue #1414) ----------------------------


def test_install_success_audit_targets_plugin() -> None:
    p = _plugin()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True, allow=True, install=_FakeInstall(result=p), recorder=recorder
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test Plugin"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 201
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_INSTALL]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_PLUGIN


def test_install_unsettled_audit_targets_server() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_INSTALL]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_install_busy_audit_targets_server() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=ServerBusyError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_INSTALL]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_resolve_apply_success_audit_targets_server() -> None:
    plan = ResolutionPlan()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        resolve_apply=_FakeUseCase(result=(plan, [], [])),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/resolve/apply"))
    assert resp.status_code == 200
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_RESOLVE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_resolve_apply_unsettled_audit_targets_server() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        resolve_apply=_FakeUseCase(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/resolve/apply"))
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_RESOLVE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_resolve_apply_busy_audit_targets_server() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        resolve_apply=_FakeUseCase(error=ServerBusyError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/resolve/apply"))
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.PLUGIN_RESOLVE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_SERVER


@pytest.mark.parametrize(
    ("route", "operation", "target_type"),
    [
        ("install", ops.PLUGIN_INSTALL, ops.TARGET_SERVER),
        ("resolve_apply", ops.PLUGIN_RESOLVE, ops.TARGET_SERVER),
        ("update", ops.PLUGIN_UPDATE, ops.TARGET_PLUGIN),
        ("remove", ops.PLUGIN_REMOVE, ops.TARGET_PLUGIN),
        ("enable", ops.PLUGIN_ENABLE, ops.TARGET_PLUGIN),
        ("disable", ops.PLUGIN_DISABLE, ops.TARGET_PLUGIN),
        ("set_side", ops.PLUGIN_SET_SIDE, ops.TARGET_PLUGIN),
    ],
)
def test_a_lost_lifecycle_lock_is_503_and_audited_as_an_error(
    route: str, operation: str, target_type: str
) -> None:
    # The lock was lost before the write it guards (issue #3927), as a busy lock
    # is refused before it: both are audited.
    recorder = RecordingAuditRecorder()
    error = LifecycleLockLostError("x")
    key = "toggle" if route in {"enable", "disable"} else route
    use_case: dict[str, Any] = {
        key: _FakeInstall(error=error)
        if route == "install"
        else _FakeUseCase(error=error)
    }
    app = _app(member=True, allow=True, recorder=recorder, **use_case)
    client = _client(app)
    base = _url(uuid.uuid4(), uuid.uuid4())
    plugin = f"{base}/{uuid.uuid4()}"
    if route == "install":
        resp = client.post(
            base,
            data={"display_name": "Test"},
            files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
        )
    elif route == "resolve_apply":
        resp = client.post(f"{base}/resolve/apply")
    elif route == "update":
        resp = client.post(f"{plugin}/update", json={"version_id": "v1"})
    elif route == "remove":
        resp = client.delete(plugin)
    elif route == "set_side":
        resp = client.post(f"{plugin}/side", json={"side": "client"})
    else:
        resp = client.post(f"{plugin}/{route}")

    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == target_type


# --- store outage (issue #3233) --------------------------------------------


def test_install_plugin_cache_outage_is_503() -> None:
    # The jar cache is reached before the plugin row is committed, and it is
    # content-addressed, so nothing is left for the retry to trip over.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        install=_FakeInstall(error=PluginCacheStorageUnavailableError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4()),
        data={"display_name": "Test"},
        files={"file": ("test.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert recorder.events == []


def test_update_plugin_cache_outage_is_503() -> None:
    app = _app(
        member=True,
        allow=True,
        update=_FakeUseCase(error=PluginCacheStorageUnavailableError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/update"),
        json={"version_id": "v1"},
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


@pytest.mark.parametrize(
    ("route", "error"),
    [
        ("enable", PluginCacheStorageUnavailableError("x")),
        ("disable", PluginCacheStorageUnavailableError("x")),
        ("set_side", PluginCacheStorageUnavailableError("x")),
        ("resolve_apply", PluginCacheStorageUnavailableError("x")),
        ("remove", ServerFileStorageUnavailableError("x")),
    ],
)
def test_a_store_outage_a_repeat_converges_from_is_503(
    route: str, error: Exception
) -> None:
    # Enable, disable and side read the cache inside the step that takes their
    # row back (issue #4001); apply stops with each dep installed whole or taken
    # back; remove commits nothing until its jar is gone (#3317). So the outage
    # is the retryable 503, with nothing audited.
    recorder = RecordingAuditRecorder()
    key = "toggle" if route in {"enable", "disable"} else route
    use_case: dict[str, Any] = {key: _FakeUseCase(error=error)}
    app = _app(member=True, allow=True, recorder=recorder, **use_case)
    client = _client(app)
    base = _url(uuid.uuid4(), uuid.uuid4())
    plugin = f"{base}/{uuid.uuid4()}"
    if route == "resolve_apply":
        resp = client.post(f"{base}/resolve/apply")
    elif route == "remove":
        resp = client.delete(plugin)
    elif route == "set_side":
        resp = client.post(f"{plugin}/side", json={"side": "client"})
    else:
        resp = client.post(f"{plugin}/{route}")

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert recorder.events == []


def test_download_client_modpack_cache_outage_on_open_is_503() -> None:
    # The first jar is opened on the stream's first iteration. The route begins
    # the stream before the headers, so an outage there chooses a status instead
    # of aborting an already-sent 200.
    async def _stream() -> AsyncIterator[bytes]:
        raise PluginCacheStorageUnavailableError("x")
        yield b""  # pragma: no cover - makes this an async generator

    app = _app(member=True, allow=True, download_modpack=_FakeUseCase(result=_stream()))
    resp = _client(app).get(_client_url(uuid.uuid4(), uuid.uuid4(), "/download"))

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_download_client_modpack_jar_missing_from_the_cache_is_409() -> None:
    # A plugin row whose cached jar is gone (a GC race or an external deletion,
    # issue #3323): the real cache adapter over a store without the key, so the
    # miss travels the production path from ``NoSuchKey`` to the route. The body
    # names no storage key or content address.
    cache = ObjectPluginCacheStore(fake_s3_factory(FakeS3Store()))
    stream = stream_client_modpack(cache, [_plugin(side="client")])

    app = _app(member=True, allow=True, download_modpack=_FakeUseCase(result=stream))
    resp = _client(app).get(_client_url(uuid.uuid4(), uuid.uuid4(), "/download"))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "plugin_jar_missing"
    assert "plugin-cache" not in resp.text
    assert "def456" not in resp.text


class _MissingJarRig:
    """A stopped Fabric server with one mod whose jar is in neither the working
    set nor the cache: the real use cases over the real cache adapter on an
    empty store, so the miss reaches the route by the production path."""

    def __init__(self, *, enabled: bool, side: str) -> None:
        self.uow = FakeUnitOfWork()
        self.server = Server(
            id=ServerId.new(),
            community_id=ServersCommunityId(uuid.uuid4()),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.FABRIC,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
        self.uow.servers.seed(self.server)
        plugin = _plugin(server_id=self.server.id.value, side=side)
        plugin.enabled = enabled
        plugin.rel_path = "mods/test.jar" if enabled else "mods/test.jar.disabled"
        self.plugin_id = plugin.id
        self.uow.plugins.seed(plugin)
        deps = {
            "uow": self.uow,
            "file_store": FakeFileStore(),
            "cache": ObjectPluginCacheStore(fake_s3_factory(FakeS3Store())),
            "clock": FakeClock(_NOW),
        }
        self.toggle = TogglePlugin(**deps)  # type: ignore[arg-type]
        self.set_side = SetPluginSide(**deps)  # type: ignore[arg-type]

    def url(self, suffix: str) -> str:
        return _url(
            self.server.community_id.value,
            self.server.id.value,
            f"/{self.plugin_id.value}{suffix}",
        )

    async def recorded(self) -> ServerPlugin:
        plugin = await self.uow.plugins.get_by_id(self.server.id, self.plugin_id)
        assert plugin is not None
        return plugin

    def assert_audited(self, recorder: RecordingAuditRecorder, operation: str) -> None:
        # The committed change is audited as the success path audits it (issue
        # #3437), although the response is the 409: the trail must not lose a
        # change that stands. The audit row has no detail column, so the event is
        # the plain success one.
        assert [
            (e.operation, e.outcome, e.community_id, e.target_type, e.target_id)
            for e in recorder.events
        ] == [
            (
                operation,
                Outcome.SUCCESS,
                self.server.community_id.value,
                ops.TARGET_PLUGIN,
                self.plugin_id.value,
            )
        ]
        assert recorder.events[0].actor_id is not None


@pytest.mark.parametrize(
    ("enabled", "action", "operation"),
    [(False, "/enable", ops.PLUGIN_ENABLE), (True, "/disable", ops.PLUGIN_DISABLE)],
)
async def test_toggle_whose_jar_is_missing_everywhere_is_409(
    enabled: bool, action: str, operation: str
) -> None:
    # The working-set file is gone too, so the reconcile falls back to the cache
    # (issue #1331) and misses there (issue #3323). The toggle is already
    # committed by then, which is what the 409 has to say -- a 404 would tell
    # the client the plugin does not exist while its new state stands.
    rig = _MissingJarRig(enabled=enabled, side="both")
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, recorder=recorder)
    app.dependency_overrides[get_toggle_plugin] = lambda: rig.toggle  # type: ignore[attr-defined]

    resp = _client(app).post(rig.url(action))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "plugin_jar_missing"
    assert "plugin-cache" not in resp.text
    assert (await rig.recorded()).enabled is not enabled
    rig.assert_audited(recorder, operation)


async def test_set_side_whose_jar_is_missing_from_the_cache_is_409() -> None:
    # An enabled client-only mod has no working-set file, so moving it to the
    # server side materializes straight from the cache, after the commit.
    rig = _MissingJarRig(enabled=True, side="client")
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, recorder=recorder)
    app.dependency_overrides[get_set_plugin_side] = lambda: rig.set_side  # type: ignore[attr-defined]

    resp = _client(app).post(rig.url("/side"), json={"side": "server"})

    assert resp.status_code == 409
    assert resp.json()["reason"] == "plugin_jar_missing"
    assert "plugin-cache" not in resp.text
    assert (await rig.recorded()).side == "server"
    rig.assert_audited(recorder, ops.PLUGIN_SET_SIDE)


class _CommittedOnlyUnitOfWork(FakeUnitOfWork):
    """A :class:`FakeUnitOfWork` whose plugin rows keep only what was committed.

    Leaving a block rolls back what the block did not commit, as the real
    adapter's exit does, so a test reads the rows a failed request leaves in the
    database rather than the fake's staged writes.
    """

    def __init__(self) -> None:
        super().__init__()
        self._committed: dict[PluginId, ServerPlugin] = {}

    async def __aenter__(self) -> _CommittedOnlyUnitOfWork:
        self._committed = dict(self.plugins.by_id)
        return self

    async def commit(self) -> None:
        await super().commit()
        self._committed = dict(self.plugins.by_id)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.plugins.by_id = dict(self._committed)


class _FailingWorkingSet(FakeFileStore):
    """A file store whose working-set writes and renames fail with ``error``.

    A rename of a file that is not there still misses first, as the store's
    does, so the reconcile step falls back to writing the jar from the cache.
    """

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def write_file(self, **_: Any) -> None:
        raise self.error

    async def rename_file(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        from_path: str,
        to_path: str,
    ) -> None:
        await self.read_file(
            community_id=community_id, server_id=server_id, rel_path=from_path
        )
        raise self.error


_JAR = b"old-jar-bytes"
_NEW_JAR = b"new-jar-bytes"


class _WriteFailureRig:
    """A stopped Fabric server whose working-set writes fail, behind the real
    plugin use cases, with at most one mod installed (issue #4001)."""

    def __init__(
        self,
        error: Exception,
        *,
        enabled: bool = True,
        side: str = "both",
        jar_in_working_set: bool = True,
        installed: bool = True,
    ) -> None:
        self.uow = _CommittedOnlyUnitOfWork()
        self.server = Server(
            id=ServerId.new(),
            community_id=ServersCommunityId(uuid.uuid4()),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.FABRIC,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
        self.uow.servers.seed(self.server)
        self.file_store = _FailingWorkingSet(error)
        self.cache = FakePluginCacheStore()
        self.plugin_id = PluginId(uuid.uuid4())
        if installed:
            plugin = _plugin(
                server_id=self.server.id.value,
                plugin_id=self.plugin_id.value,
                side=side,
            )
            plugin.loader_type = LoaderType.MOD
            plugin.source = PluginSource.MODRINTH
            plugin.source_project_id = "proj-1"
            plugin.source_version_id = "ver-1"
            plugin.filename = "old.jar"
            plugin.enabled = enabled
            plugin.rel_path = "mods/old.jar" if enabled else "mods/old.jar.disabled"
            plugin.sha256 = hashlib.sha256(_JAR).hexdigest()
            self.uow.plugins.seed(plugin)
            self.cache.blobs[plugin.sha256] = _JAR
            if jar_in_working_set and side != "client":
                self.file_store.files[plugin.rel_path] = _JAR
        self.catalog = FakeCatalogProvider()
        new_file = CatalogFile(
            url="https://cdn.modrinth.com/data/new.jar",
            filename="new.jar",
            size=len(_NEW_JAR),
            sha512=hashlib.sha512(_NEW_JAR).hexdigest(),
            primary=True,
        )
        self.catalog.seed_project(
            CatalogProject(
                project_id="proj-1",
                slug="proj",
                title="Proj",
                description="",
                body="",
                author=None,
                icon_url=None,
                downloads=0,
                categories=[],
                game_versions=["1.21.1"],
                loaders=["fabric"],
            ),
            [
                CatalogVersion(
                    version_id="ver-2",
                    version_number="2.0",
                    name="Proj 2.0",
                    game_versions=["1.21.1"],
                    loaders=["fabric"],
                    files=[new_file],
                    date_published="2026-06-01T00:00:00Z",
                )
            ],
        )
        self.catalog.seed_file(new_file.url, _NEW_JAR)

    def seed_dependent(self) -> None:
        """Seed a client mod that requires the catalog's ``proj-1``, so a
        resolve/apply installs it."""

        dependent = _plugin(server_id=self.server.id.value, side="client")
        dependent.mod_identifier = "dependent"
        dependent.dependencies = [
            {
                "mod_identifier": "dep",
                "version_range": "",
                "required": True,
                "conflict": False,
                "project_id": "proj-1",
            }
        ]
        self.uow.plugins.seed(dependent)

    def app(self, file_store: FileStore | None) -> object:
        deps: dict[str, Any] = {
            "uow": self.uow,
            "file_store": file_store or self.file_store,
            "cache": self.cache,
            "clock": FakeClock(_NOW),
        }
        app = _app(member=True, allow=True)
        overrides = app.dependency_overrides  # type: ignore[attr-defined]
        overrides[get_install_plugin] = lambda: InstallPlugin(**deps)
        overrides[get_install_from_catalog] = lambda: InstallFromCatalog(
            catalog=self.catalog, **deps
        )
        overrides[get_update_plugin] = lambda: UpdatePlugin(
            catalog=self.catalog, **deps
        )
        overrides[get_toggle_plugin] = lambda: TogglePlugin(**deps)
        overrides[get_set_plugin_side] = lambda: SetPluginSide(**deps)
        overrides[get_apply_plugin_resolution] = lambda: ApplyPluginResolution(
            self.uow, self.catalog, InstallFromCatalog(catalog=self.catalog, **deps)
        )
        return app

    def send(self, request: str, file_store: FileStore | None = None) -> Any:
        client = _client(self.app(file_store))
        community, server = self.server.community_id.value, self.server.id.value
        plugin = f"/{self.plugin_id.value}"
        if request == "install":
            return client.post(
                _url(community, server),
                data={"display_name": "New"},
                files={"file": ("new.jar", _NEW_JAR, "application/java-archive")},
            )
        if request == "catalog install":
            return client.post(
                f"/api/communities/{community}/servers/{server}/catalog/install",
                json={"project_id": "proj-1", "version_id": "ver-2"},
            )
        if request == "resolve/apply":
            return client.post(_url(community, server, "/resolve/apply"))
        if request == "update":
            return client.post(
                _url(community, server, f"{plugin}/update"),
                json={"version_id": "ver-2"},
            )
        if request == "side":
            return client.post(
                _url(community, server, f"{plugin}/side"), json={"side": "server"}
            )
        return client.post(_url(community, server, f"{plugin}/{request}"))

    def state(self) -> tuple[list[ServerPlugin], dict[str, bytes]]:
        rows = sorted(self.uow.plugins.by_id.values(), key=lambda p: str(p.id.value))
        return rows, dict(self.file_store.files)


# Each request whose working-set write or rename runs after its row is written,
# with the plugin state it starts from: the request, then the rig's arguments.
_WRITE_FAILURE_CASES = [
    pytest.param("install", {"installed": False}, id="install"),
    pytest.param("catalog install", {"installed": False}, id="catalog-install"),
    pytest.param("update", {}, id="update"),
    pytest.param("update", {"enabled": False}, id="update-while-disabled"),
    pytest.param("enable", {"enabled": False}, id="enable"),
    pytest.param(
        "enable",
        {"enabled": False, "jar_in_working_set": False},
        id="enable-from-the-cache",
    ),
    pytest.param("disable", {}, id="disable"),
    pytest.param("side", {"side": "client"}, id="side"),
    pytest.param(
        "side", {"side": "client", "enabled": False}, id="side-while-disabled"
    ),
]


@pytest.mark.parametrize(
    ("request_name", "rig_args"),
    [
        *_WRITE_FAILURE_CASES,
        pytest.param("resolve/apply", {"installed": False}, id="resolve-apply"),
    ],
)
def test_a_failed_working_set_write_leaves_the_row_and_the_jar_as_they_were(
    request_name: str, rig_args: dict[str, Any]
) -> None:
    # The row is committed before the working set is written (issues #1706,
    # #1826), so a failed write must take the row back (issue #4001): the
    # plugin list and the working set then still describe the same jar, and the
    # outage is the 503 a repeat converges from (#3317). An apply stops there.
    rig = _WriteFailureRig(ServerFileStorageUnavailableError("down"), **rig_args)
    if request_name == "resolve/apply":
        rig.seed_dependent()
    before = rig.state()

    resp = rig.send(request_name)

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert rig.state() == before


@pytest.mark.parametrize("reason", ["invalid_path", "name_too_long"])
@pytest.mark.parametrize(("request_name", "rig_args"), _WRITE_FAILURE_CASES)
def test_a_working_set_path_the_store_refuses_is_a_named_422(
    request_name: str, rig_args: dict[str, Any], reason: str
) -> None:
    # A path or name the store refuses on the write is the client's 422, named
    # as the store names it, never a 500, and nothing is left changed (#4001).
    rig = _WriteFailureRig(InvalidFilePathError("x", reason=reason), **rig_args)
    before = rig.state()

    resp = rig.send(request_name)

    assert resp.status_code == 422
    assert resp.json()["reason"] == reason
    assert rig.state() == before


@pytest.mark.parametrize(
    ("request_name", "rig_args"),
    [
        pytest.param("install", {"installed": False}, id="install"),
        pytest.param("catalog install", {"installed": False}, id="catalog-install"),
        pytest.param("resolve/apply", {"installed": False}, id="resolve-apply"),
        pytest.param("update", {}, id="update"),
        pytest.param("enable", {"enabled": False}, id="enable"),
        pytest.param("disable", {}, id="disable"),
        pytest.param("side", {"side": "client"}, id="side"),
    ],
)
async def test_a_content_directory_that_is_a_regular_file_is_a_named_409(
    request_name: str, rig_args: dict[str, Any], tmp_path: Path
) -> None:
    # Every request that writes a jar into the content directory answers as the
    # files routes do when a file is in the way (issue #4233), on a real store,
    # with the rows and everything the store holds left as they were.
    rig = _WriteFailureRig(AssertionError("the real store is used"), **rig_args)
    if request_name == "resolve/apply":
        rig.seed_dependent()
    storage = FsStorage(tmp_path)
    await storage.write_file(
        StorageCommunityId(rig.server.community_id.value),
        StorageServerId(rig.server.id.value),
        RelPath("mods"),
        b"not a directory",
    )

    def state() -> tuple[list[ServerPlugin], dict[Path, bytes | None]]:
        tree = {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
        return rig.state()[0], tree

    before = state()

    resp = rig.send(request_name, StorageFileStoreAdapter(storage=storage))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert state() == before


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize(
    ("request_name", "rig_args", "target"),
    [
        pytest.param("enable", {"enabled": False}, "mods/old.jar", id="enable"),
        pytest.param("disable", {}, "mods/old.jar.disabled", id="disable"),
    ],
)
@pytest.mark.parametrize(
    ("occupant", "jar_in_working_set"),
    [
        pytest.param("directory", True, id="directory"),
        pytest.param("file", True, id="file"),
        pytest.param("file", False, id="file-jar-missing"),
    ],
)
async def test_an_entry_at_the_name_the_jar_moves_to_is_a_named_409(
    request_name: str,
    rig_args: dict[str, Any],
    target: str,
    occupant: str,
    jar_in_working_set: bool,
    backend: str,
    tmp_path: Path,
) -> None:
    # Enable and disable rename the jar, and a directory (issue #4351) or a file
    # that is not the jar (issue #4680) already at the new name is in the way:
    # the files routes' rename answer to an existing destination, on either
    # backend, with the row and the store unchanged. A jar missing from the
    # working set is written from the cache instead, and the file in the way is
    # kept the same.
    rig = _WriteFailureRig(AssertionError("the real store is used"), **rig_args)
    s3 = FakeS3Store()
    storage = (
        FsStorage(tmp_path) if backend == "fs" else ObjectStorage(fake_s3_factory(s3))
    )
    community = StorageCommunityId(rig.server.community_id.value)
    server = StorageServerId(rig.server.id.value)
    (plugin,) = rig.uow.plugins.by_id.values()
    if jar_in_working_set:
        await storage.write_file(community, server, RelPath(plugin.rel_path), _JAR)
    if occupant == "directory":
        await storage.write_file(community, server, RelPath(f"{target}/keep.txt"), b"x")
    else:
        await storage.write_file(community, server, RelPath(target), b"not the jar")

    def state() -> tuple[list[ServerPlugin], dict[Any, bytes | None]]:
        if backend == "object":
            return rig.state()[0], dict(s3.objects)
        tree = {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
        return rig.state()[0], tree

    before = state()

    resp = rig.send(request_name, StorageFileStoreAdapter(storage=storage))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert state() == before


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize(
    ("request_name", "rig_args", "target"),
    [
        pytest.param("enable", {"enabled": False}, "mods/old.jar", id="enable"),
        pytest.param("disable", {}, "mods/old.jar.disabled", id="disable"),
    ],
)
async def test_a_copy_of_the_jar_at_the_name_it_moves_to_does_not_refuse_it(
    request_name: str,
    rig_args: dict[str, Any],
    target: str,
    backend: str,
    tmp_path: Path,
) -> None:
    # A move the object store stopped between its copy and its delete leaves the
    # jar under both names. A row with no recorded hash (one from before the
    # hash was recorded, or a restore whose cache put failed) still moves its
    # jar over that copy, which holds the same bytes as the file it moves
    # (issue #4680).
    rig = _WriteFailureRig(AssertionError("the real store is used"), **rig_args)
    storage = (
        FsStorage(tmp_path)
        if backend == "fs"
        else ObjectStorage(fake_s3_factory(FakeS3Store()))
    )
    community = StorageCommunityId(rig.server.community_id.value)
    server = StorageServerId(rig.server.id.value)
    (plugin,) = rig.uow.plugins.by_id.values()
    plugin.sha256 = None
    source = plugin.rel_path
    await storage.write_file(community, server, RelPath(source), _JAR)
    await storage.write_file(community, server, RelPath(target), _JAR)

    resp = rig.send(request_name, StorageFileStoreAdapter(storage=storage))

    assert resp.status_code == 200
    assert resp.json()["rel_path"] == target
    assert await storage.read_file(community, server, RelPath(target)) == _JAR
    assert not await storage.path_exists(community, server, RelPath(source))


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize(
    ("request_name", "rig_args", "target"),
    [
        pytest.param("side", {"side": "client"}, "mods/old.jar", id="side"),
        pytest.param("install", {"installed": False}, "mods/new.jar", id="install"),
        pytest.param(
            "catalog install",
            {"installed": False},
            "mods/new.jar",
            id="catalog-install",
        ),
        pytest.param("update", {}, "mods/new.jar", id="update-to-a-new-name"),
    ],
)
async def test_a_file_at_the_name_a_jar_is_written_to_is_a_named_409(
    request_name: str,
    rig_args: dict[str, Any],
    target: str,
    backend: str,
    tmp_path: Path,
) -> None:
    # A side change writes the jar from the cache, and an install or an update
    # to a new file name writes the new jar, at a name a file that is not the
    # jar may already hold (issue #4684): it is refused as an enable or a
    # disable is (issue #4680), on either backend, with the rows and the store
    # unchanged.
    rig = _WriteFailureRig(AssertionError("the real store is used"), **rig_args)
    s3 = FakeS3Store()
    storage = (
        FsStorage(tmp_path) if backend == "fs" else ObjectStorage(fake_s3_factory(s3))
    )
    community = StorageCommunityId(rig.server.community_id.value)
    server = StorageServerId(rig.server.id.value)
    for rel_path, content in rig.file_store.files.items():
        await storage.write_file(community, server, RelPath(rel_path), content)
    await storage.write_file(community, server, RelPath(target), b"not the jar")

    def state() -> tuple[list[ServerPlugin], dict[Any, bytes | None]]:
        if backend == "object":
            return rig.state()[0], dict(s3.objects)
        tree = {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
        return rig.state()[0], tree

    before = state()

    resp = rig.send(request_name, StorageFileStoreAdapter(storage=storage))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert state() == before


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize("folder", ["holding-a-file", "empty"])
async def test_a_folder_at_the_name_an_update_keeps_is_a_named_409(
    folder: str, backend: str, tmp_path: Path
) -> None:
    # An update whose new version keeps the plugin's file name writes the new
    # jar over the plugin's own, and a folder standing at that name instead is
    # in the way as at a new name (issue #4679): the same 409, on either
    # backend, with the row and the store unchanged.
    rig = _WriteFailureRig(AssertionError("the real store is used"))
    s3 = FakeS3Store()
    storage = (
        FsStorage(tmp_path) if backend == "fs" else ObjectStorage(fake_s3_factory(s3))
    )
    community = StorageCommunityId(rig.server.community_id.value)
    server = StorageServerId(rig.server.id.value)
    (plugin,) = rig.uow.plugins.by_id.values()
    plugin.rel_path = "mods/new.jar"
    plugin.filename = "new.jar"
    await storage.write_file(community, server, RelPath("mods/keep.txt"), b"keep")
    if folder == "holding-a-file":
        await storage.write_file(
            community, server, RelPath("mods/new.jar/keep.txt"), b"x"
        )
    else:
        await storage.make_dir(community, server, RelPath("mods/new.jar"))

    def state() -> tuple[list[ServerPlugin], dict[Any, bytes | None]]:
        if backend == "object":
            return rig.state()[0], dict(s3.objects)
        tree = {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
        return rig.state()[0], tree

    before = state()

    resp = rig.send("update", StorageFileStoreAdapter(storage=storage))

    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert state() == before


class _DownForTheFirstCheck(StorageFileStoreAdapter):
    """The real store, whose first ``path_exists`` answers an outage."""

    def __init__(self, *, storage: Any) -> None:
        super().__init__(storage=storage)
        self.down = True

    async def path_exists(self, **kwargs: Any) -> bool:
        if self.down:
            self.down = False
            raise ServerFileStorageUnavailableError("down")
        return await super().path_exists(**kwargs)


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize(
    ("request_name", "rig_args", "target"),
    [
        pytest.param("enable", {"enabled": False}, "mods/old.jar", id="enable"),
        pytest.param(
            "enable",
            {"enabled": False, "jar_in_working_set": False},
            "mods/old.jar",
            id="enable-jar-missing",
        ),
        pytest.param(
            "disable",
            {"jar_in_working_set": False},
            "mods/old.jar.disabled",
            id="disable-jar-missing",
        ),
        pytest.param("side", {"side": "client"}, "mods/old.jar", id="side"),
        pytest.param(
            "side",
            {"side": "client", "enabled": False},
            "mods/old.jar.disabled",
            id="side-while-disabled",
        ),
    ],
)
async def test_an_outage_on_the_check_of_a_name_another_file_holds_is_a_named_409(
    request_name: str,
    rig_args: dict[str, Any],
    target: str,
    backend: str,
    tmp_path: Path,
) -> None:
    # The first thing these requests ask the store is whether the name the jar
    # goes to is taken, and the store answers that with one outage. Nothing has
    # moved, so the file at the name is not taken for the jar (issue #4699): it
    # is refused as without the outage (issues #4680, #4684), on either
    # backend, with the row and the store unchanged.
    rig = _WriteFailureRig(AssertionError("the real store is used"), **rig_args)
    s3 = FakeS3Store()
    storage = (
        FsStorage(tmp_path) if backend == "fs" else ObjectStorage(fake_s3_factory(s3))
    )
    community = StorageCommunityId(rig.server.community_id.value)
    server = StorageServerId(rig.server.id.value)
    for rel_path, content in rig.file_store.files.items():
        await storage.write_file(community, server, RelPath(rel_path), content)
    await storage.write_file(community, server, RelPath(target), b"not the jar")

    def state() -> tuple[list[ServerPlugin], dict[Any, bytes | None]]:
        if backend == "object":
            return rig.state()[0], dict(s3.objects)
        tree = {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}
        return rig.state()[0], tree

    before = state()
    store = _DownForTheFirstCheck(storage=storage)

    resp = rig.send(request_name, store)

    assert not store.down
    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert state() == before


# --- the install reads the jar as a stream (issue #3365) --------------------
#
# The install reads the part where the request spooled it, a chunk at a time,
# to parse its manifest, hash it, cache it and write it into the working set. It
# used to read the whole part into memory first. The jar stores random bytes,
# so it is as large as what it holds.

_STREAMED_BYTES = 48 * 1024 * 1024
# The most the install may hold at once: a few of its 1 MiB reads and the
# multipart parser's own buffer.
_STREAMED_PEAK = 12 * 1024 * 1024


class _HashingPluginCache(FakePluginCacheStore):
    """A cache that hashes each jar it is handed, a chunk at a time, and keeps
    none of it, as the object adapter uploads it in parts."""

    def __init__(self) -> None:
        super().__init__()
        self.digests: dict[str, str] = {}

    async def put(
        self, sha256: str, stream: AsyncIterator[bytes], *, rewrite: bool = False
    ) -> None:
        digest = hashlib.sha256()
        async for chunk in stream:
            digest.update(chunk)
        self.digests[sha256] = digest.hexdigest()


async def test_an_install_is_parsed_cached_and_written_from_its_spool(
    shared_app: FastAPI, body_credential: dict[str, str], tmp_path: Path
) -> None:
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        Server(
            id=ServerId(server_id),
            community_id=ServersCommunityId(community_id),
            name=ServerName("survival"),
            mc_edition="java",
            mc_version="1.21.1",
            server_type=ServerType.PAPER,
            config={},
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPED,
            observed_at=_NOW,
            assigned_worker_id=None,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    storage = FsStorage(tmp_path / "store")
    cache = _HashingPluginCache()
    install = InstallPlugin(
        uow=uow,
        file_store=StorageFileStoreAdapter(storage=storage),
        cache=cache,
        clock=FakeClock(_NOW),
    )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_install_plugin] = lambda: install
    payload = tmp_path / "big.jar"
    with zipfile.ZipFile(payload, "w") as jar:
        jar.writestr("plugin.yml", "name: Big\nversion: 1.0.0\nmain: big.Big\n")
        jar.writestr("big.bin", random.randbytes(_STREAMED_BYTES))
    headers, body = multipart_from(
        payload, filename="big.jar", fields={"display_name": "Big"}
    )

    async with shared_app.router.lifespan_context(shared_app):
        result, peak = await traced_peak(
            _request(
                app,
                "POST",
                _url(community_id, server_id),
                body,
                headers={**headers, **body_credential},
            )
        )

    assert result.status == 201, result.body
    assert peak < _STREAMED_PEAK, peak
    jar_sha256 = hashlib.sha256(payload.read_bytes()).hexdigest()
    [plugin] = await uow.plugins.list_for_server(ServerId(server_id))
    assert plugin.mod_identifier is not None
    assert plugin.size_bytes == payload.stat().st_size
    assert cache.digests == {jar_sha256: jar_sha256}
    written = await storage.read_file(
        StorageCommunityId(community_id),
        StorageServerId(server_id),
        RelPath("plugins/big.jar"),
    )
    assert hashlib.sha256(written).hexdigest() == jar_sha256
