"""Endpoint tests for the whole-server export / import routes (issue #274).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies:

- the two-layer gate (non-member -> 404, member-without-permission -> 403);
- export is gated by ``file:read`` and streams ``application/zip``; a running
  server is 409 ``server_unsettled`` and audited DENIED;
- the export download grant (issue #2352): the mint's gate and pre-flight,
  redemption without an ``Authorization`` header, and the grant's binding;
- import is gated by ``server:create`` (multipart) and maps the domain errors:
  invalid metadata -> 422, name conflict -> 409, a racer taking the
  auto-assigned game port or slug -> 409, slug exhaustion -> 503,
  oversized -> 413, seed failure -> 503;
- the success audit codes (``server:export`` / ``server:import``).
"""

from __future__ import annotations

import datetime as dt
import errno
import io
import json
import logging
import os
import random
import tempfile
import uuid
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO, cast

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import UploadFile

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
    get_archive_upload_admission,
    get_audit_recorder,
    get_authenticate_download_grant,
    get_authenticate_request,
    get_current_user,
    get_export_server,
    get_import_server,
    get_membership_visibility,
    get_permission_checker,
    get_resolve_server_export,
    get_token_service,
)
from mc_server_dashboard_api.download_cookie import DOWNLOAD_COOKIE_NAME
from mc_server_dashboard_api.identity.adapters.token_service import JwtTokenService
from mc_server_dashboard_api.identity.application.authenticate_download_grant import (
    AuthenticateDownloadGrant,
)
from mc_server_dashboard_api.identity.application.authenticate_request import (
    AuthenticateRequest,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.adapters.cronsim_next_run_calculator import (
    CronsimNextRunCalculator,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.application import export_import
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.export_import import (
    EXPORT_FORMAT_VERSION,
    EXPORT_METADATA_FILENAME,
    ExportServer,
    ImportServer,
    ResolveServerExport,
    ServerExport,
    export_download_grant_resource,
)
from mc_server_dashboard_api.servers.application.files import ArchiveSpill
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommunityNotFoundError,
    FileTooLargeError,
    InvalidExportMetadataError,
    InvalidFilePathError,
    PortAlreadyTakenError,
    ServerAssignedError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNameAlreadyExistsError,
    ServerNotFoundError,
    SlugAlreadyTakenError,
    SlugExhaustedError,
    UnreadableArchiveError,
    UploadBusyError,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    FileEntry,
    FileStore,
    VersionOrigin,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.schedule import (
    Cadence,
    Schedule,
    ScheduleAction,
    ScheduleId,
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
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.identity.fakes import FakeClock, FakeUnitOfWork, make_user
from tests.servers.fakes import (
    ExitHookUnitOfWork,
    FakeFileStore,
    FakeLifecycleLock,
    FakePluginCacheStore,
    FakeVersionValidator,
)
from tests.servers.fakes import FakeClock as ServersFakeClock
from tests.servers.fakes import FakeUnitOfWork as ServersFakeUnitOfWork
from tests.servers.streamed_upload import multipart_from, traced_peak
from tests.servers.test_backup_plugin_reconcile import _fabric_jar
from tests.servers.test_export_import import _UNREADABLE_IMPORTS
from tests.servers.upload_filenames import post_raw_upload
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.test_http_body_limit import _request

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)

# A 32-byte HS256 key; the value is irrelevant, only that mint and verify share it.
_SIGNING_KEY = "0123456789abcdef0123456789abcdef"
_GRANT_TTL_SECONDS = 30
_COOKIE_TTL_SECONDS = 900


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


class _FakeExport:
    """Fake :class:`ExportServer`, carrying its exact call signature (#2522)."""

    def __init__(
        self,
        *,
        chunks: list[bytes] | None = None,
        error: Exception | None = None,
        stream_error: Exception | None = None,
        server_name: str = "survival",
    ) -> None:
        self._chunks = chunks or [b"zip-bytes"]
        self._error = error
        # Raised on the stream's first iteration, where the adapter's zip pins
        # the working set and lists its root.
        self._stream_error = stream_error
        self._server_name = server_name
        # The real zip is built inside the returned generator (the adapter's
        # export_dir is lazy), so "the stream was opened" is that body running.
        self.stream_started = False

    async def __call__(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        with_schedules: bool = False,
    ) -> ServerExport:
        if self._error is not None:
            raise self._error

        async def _gen() -> AsyncIterator[bytes]:
            self.stream_started = True
            if self._stream_error is not None:
                raise self._stream_error
            for chunk in self._chunks:
                yield chunk

        return ServerExport(server_name=self._server_name, stream=_gen())


class _FakeResolveExport:
    """Fake :class:`ResolveServerExport` — the grant mint's export pre-flight.

    Carries the real use case's exact call signature (#2522).
    """

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error

    async def __call__(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        with_schedules: bool = False,
    ) -> None:
        if self._error is not None:
            raise self._error


class _FakeImport:
    """Fake :class:`ImportServer`, carrying its exact call signature (#2522)."""

    def __init__(
        self, *, result: Server | None = None, error: Exception | None = None
    ) -> None:
        self._result = result
        self._error = error
        self.calls: list[dict[str, object]] = []

    async def __call__(
        self,
        *,
        community_id: ServersCommunityId,
        name: str,
        content: BinaryIO,
        server_type: str | None = None,
        mc_version: str | None = None,
    ) -> Server:
        self.calls.append(
            {
                "community_id": community_id,
                "name": name,
                "content": content.read(),
                "server_type": server_type,
                "mc_version": mc_version,
            }
        )
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


def _server_entity(*, community_id: uuid.UUID, name: str = "imported") -> Server:
    return Server(
        id=ServerId(uuid.uuid4()),
        community_id=ServersCommunityId(community_id),
        name=ServerName(name),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
        game_port=25565,
    )


def _client(app: object) -> TestClient:
    return enter_client(TestClient(app))  # type: ignore[arg-type]


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


# Set by _app so the export-download tests can mint real access tokens and grants
# against the same signing key and clock the app under test verifies with.
_clock: FakeClock
_tokens: JwtTokenService
_user: User


def _app(
    *,
    member: bool,
    allow: bool,
    subject: User | None = None,
    export: _FakeExport | ExportServer | None = None,
    resolve_export: _FakeResolveExport | ResolveServerExport | None = None,
    import_: _FakeImport | ImportServer | None = None,
    recorder: RecordingAuditRecorder | None = None,
) -> object:
    global _clock, _tokens, _user
    app = _shared_app
    app.dependency_overrides.clear()
    _user = subject if subject is not None else make_user()
    _clock = FakeClock(_NOW)
    _tokens = JwtTokenService(
        signing_key=_SIGNING_KEY,
        algorithm="HS256",
        access_ttl=dt.timedelta(minutes=15),
        download_grant_ttl=dt.timedelta(seconds=_GRANT_TTL_SECONDS),
        download_cookie_ttl=dt.timedelta(seconds=_COOKIE_TTL_SECONDS),
        clock=_clock,
    )
    identity_uow = FakeUnitOfWork()
    identity_uow.users.seed(_user)
    app.dependency_overrides[get_current_user] = lambda: _user
    # The export download resolves its subject itself (Bearer *or* grant), so it
    # goes through these two use cases rather than get_current_user.
    app.dependency_overrides[get_authenticate_request] = lambda: AuthenticateRequest(
        uow=identity_uow, tokens=_tokens
    )
    app.dependency_overrides[get_authenticate_download_grant] = lambda: (
        AuthenticateDownloadGrant(uow=identity_uow, tokens=_tokens)
    )
    app.dependency_overrides[get_token_service] = lambda: _tokens
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=member
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=allow)
    if export is not None:
        app.dependency_overrides[get_export_server] = lambda: export
    if resolve_export is not None:
        app.dependency_overrides[get_resolve_server_export] = lambda: resolve_export
    if import_ is not None:
        app.dependency_overrides[get_import_server] = lambda: import_
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return app


def _bearer() -> dict[str, str]:
    return {"Authorization": f"Bearer {_tokens.issue_access_token(_user.id)}"}


def _zip_upload() -> tuple[dict[str, tuple[str, bytes, str]], dict[str, str]]:
    """Build the (files, data) pair for the import multipart POST."""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        zf.writestr("export_metadata.json", b"{}")
    files = {"file": ("server.zip", buf.getvalue(), "application/zip")}
    data = {"name": "imported"}
    return files, data


# --- export ----------------------------------------------------------------


def _export_url(community: uuid.UUID, server: uuid.UUID) -> str:
    return f"/api/communities/{community}/servers/{server}/export"


def test_non_member_gets_404_on_export() -> None:
    app = _app(member=False, allow=True, export=_FakeExport())
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_export() -> None:
    app = _app(member=True, allow=False, export=_FakeExport())
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    assert resp.status_code == 403


def test_export_streams_zip_and_audits() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        export=_FakeExport(chunks=[b"zip", b"-bytes"]),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert resp.content == b"zip-bytes"
    assert [e.operation for e in recorder.events] == [ops.SERVER_EXPORT]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_export_names_the_zip_after_the_server() -> None:
    # A client that navigates the URL rather than being told the filename (a pasted
    # grant link, a CLI fetch) would otherwise save the last path segment, "export".
    app = _app(member=True, allow=True, export=_FakeExport(server_name="survival"))
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    assert resp.status_code == 200
    assert (
        resp.headers["content-disposition"]
        == "attachment; filename=\"survival.zip\"; filename*=UTF-8''survival.zip"
    )


def test_export_non_ascii_server_name_uses_the_rfc5987_form() -> None:
    # A server name is free-form, so it can be non-ASCII; the raw name would 500 on
    # the latin-1 header encode, so it rides percent-encoded in filename*.
    app = _app(member=True, allow=True, export=_FakeExport(server_name="サバイバル"))
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    assert resp.status_code == 200
    cd = resp.headers["content-disposition"]
    assert 'filename="_____.zip"' in cd  # 5 non-ASCII kana -> 5 underscores
    assert "filename*=UTF-8''%E3%82%B5%E3%83%90%E3%82%A4%E3%83%90%E3%83%AB.zip" in cd


def test_export_server_name_with_path_separators_cannot_traverse() -> None:
    # Only whitespace is trimmed off a server name, so it can hold separators; the
    # saved file must not escape the client's download directory.
    app = _app(member=True, allow=True, export=_FakeExport(server_name="../../etc/pw"))
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    assert resp.status_code == 200
    assert (
        resp.headers["content-disposition"]
        == "attachment; filename=\"pw.zip\"; filename*=UTF-8''pw.zip"
    )


def test_export_running_is_409_and_audits_denied() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        export=_FakeExport(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"
    assert [e.operation for e in recorder.events] == [ops.SERVER_EXPORT]
    assert recorder.events[0].outcome is Outcome.DENIED


@pytest.mark.parametrize("route", ["export", "download-grant"])
def test_export_of_a_server_a_worker_still_holds_is_409_and_audits_denied(
    route: str,
) -> None:
    # An export of ``current`` while the stop still holds its Worker would lack
    # the final snapshot in flight (issue #3998).
    recorder = RecordingAuditRecorder()
    error = ServerAssignedError("x")
    if route == "export":
        app = _app(
            member=True, allow=True, export=_FakeExport(error=error), recorder=recorder
        )
    else:
        app = _app(
            member=True,
            allow=True,
            resolve_export=_FakeResolveExport(error=error),
            recorder=recorder,
        )
    client = _client(app)
    if route == "export":
        resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()), headers=_bearer())
    else:
        resp = _mint(client, uuid.uuid4(), uuid.uuid4())
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_assigned"
    assert [e.operation for e in recorder.events] == [ops.SERVER_EXPORT]
    assert recorder.events[0].outcome is Outcome.DENIED


@pytest.mark.parametrize("route", ["export", "download-grant"])
def test_export_of_a_server_whose_creation_did_not_finish_is_409_and_exports_nothing(
    route: str,
) -> None:
    # The working set of a server whose create seed or import did not finish is
    # only what was written (issue #4065). Its archive would import as a whole
    # server that can start, so the export is refused as the start is, and the
    # grant's pre-flight answers what the export would (issue #4069).
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.creation_incomplete = True
    uow = ServersFakeUnitOfWork()
    uow.servers.seed(server)
    store = FakeFileStore()
    store.files["world/level.dat"] = b"partial"
    recorder = RecordingAuditRecorder()
    if route == "export":
        export = ExportServer(uow=uow, clock=ServersFakeClock(_NOW), file_store=store)
        app = _app(member=True, allow=True, export=export, recorder=recorder)
    else:
        resolve = ResolveServerExport(
            uow=uow, clock=ServersFakeClock(_NOW), file_store=store
        )
        app = _app(member=True, allow=True, resolve_export=resolve, recorder=recorder)
    client = _client(app)
    if route == "export":
        resp = client.get(_export_url(community, server.id.value), headers=_bearer())
    else:
        resp = _mint(client, community, server.id.value)
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["reason"] == "creation_incomplete"
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.SERVER_EXPORT, Outcome.DENIED)
    ]


@pytest.mark.parametrize("route", ["export", "download-grant"])
def test_export_of_a_server_whose_delete_did_not_finish_is_409_and_audits_denied(
    route: str,
) -> None:
    # A server whose delete got past its prune refuses the export (issue #4813),
    # and the refusal is audited as the export's other 409s are (issue #5013).
    # The grant's pre-flight records the row the download would have; a HEAD
    # probe is not an export and records nothing.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    server.deletion_incomplete = True
    uow = ServersFakeUnitOfWork()
    uow.servers.seed(server)
    store = FakeFileStore()
    recorder = RecordingAuditRecorder()
    if route == "export":
        export = ExportServer(uow=uow, clock=ServersFakeClock(_NOW), file_store=store)
        app = _app(member=True, allow=True, export=export, recorder=recorder)
    else:
        resolve = ResolveServerExport(
            uow=uow, clock=ServersFakeClock(_NOW), file_store=store
        )
        app = _app(member=True, allow=True, resolve_export=resolve, recorder=recorder)
    client = _client(app)
    if route == "export":
        probe = client.head(_export_url(community, server.id.value), headers=_bearer())
        assert probe.status_code == 409
        assert recorder.events == []
        resp = client.get(_export_url(community, server.id.value), headers=_bearer())
    else:
        resp = _mint(client, community, server.id.value)
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["reason"] == "deletion_incomplete"
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.SERVER_EXPORT, Outcome.DENIED)
    ]


def _issue_5025_plugins(case: str) -> list[dict[str, object]]:
    # The plugin entries of the crafted descriptors issue #5025 imported. Each
    # passes every cap the import reads, and the export of the server made from
    # it did not.
    def entry(i: int, **fields: object) -> dict[str, object]:
        return {"rel_path": f"mods/m{i}.jar", "filename": f"m{i}.jar", **fields}

    if case == "a 1,000,000 x e-acute description":
        return [entry(0, description="é" * 1_000_000)]
    if case == "50,000 catalog dependencies":
        dependency = {"project_id": "p", "required": True}
        return [entry(0, catalog_dependencies=[dependency] * 50_000)]
    if case == "3,900 rows":
        return [entry(i) for i in range(3_900)]
    # Named in 200 astral letters each, with the digests an upload stores.
    return [
        entry(
            i,
            display_name="\U0001d400" * 200,
            checksum_sha512="a" * 128,
            sha256="b" * 64,
            size_bytes=1024,
        )
        for i in range(700)
    ]


@pytest.mark.parametrize(
    "case",
    [
        "a 1,000,000 x e-acute description",
        "50,000 catalog dependencies",
        "3,900 rows",
        "700 rows named in 200 astral letters",
    ],
)
@pytest.mark.parametrize("route", ["export", "download-grant"])
def test_export_whose_descriptor_the_import_would_refuse_is_409_and_audits_denied(
    route: str, case: str, body_credential: dict[str, str]
) -> None:
    # The descriptor stays past the 2 MiB the import reads once its entries have
    # given up their manifest fields, so the export is refused before any byte
    # is sent, rather than written for its own import to refuse (issue #5025).
    # The grant's pre-flight answers what the export would.
    community = uuid.uuid4()
    uow, store = ServersFakeUnitOfWork(), FakeFileStore()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        import_=_real_import(uow, store),
        export=ExportServer(uow=uow, clock=ServersFakeClock(_NOW), file_store=store),
        resolve_export=ResolveServerExport(
            uow=uow, clock=ServersFakeClock(_NOW), file_store=store
        ),
        recorder=recorder,
    )
    client = _client(app)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, mode="w") as zf:
        zf.writestr(
            EXPORT_METADATA_FILENAME,
            json.dumps(
                {
                    "format": EXPORT_FORMAT_VERSION,
                    "name": "crafted",
                    "mc_edition": "java",
                    "mc_version": "1.21.1",
                    "server_type": "fabric",
                    "exported_at": _NOW.isoformat(),
                    "plugins": _issue_5025_plugins(case),
                },
                ensure_ascii=False,
            ).encode("utf-8"),
        )
    imported = client.post(
        f"/api/communities/{community}/servers/import",
        files={"file": ("server.zip", archive.getvalue(), "application/zip")},
        data={"name": "imported"},
        headers=body_credential,
    )
    assert imported.status_code == 201, imported.json()
    server_id = uuid.UUID(imported.json()["id"])
    recorder.events.clear()

    if route == "export":
        probe = client.head(_export_url(community, server_id), headers=_bearer())
        assert probe.status_code == 409
        assert recorder.events == []
        resp = client.get(_export_url(community, server_id), headers=_bearer())
    else:
        resp = _mint(client, community, server_id)
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["reason"] == "export_metadata_too_large"
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.SERVER_EXPORT, Outcome.DENIED)
    ]


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        pytest.param({"a.txt": b"a", "world/b.dat": b"b"}, "export_too_many_files"),
        pytest.param({"world/b.dat": bytes(4096)}, "export_too_large"),
    ],
)
@pytest.mark.parametrize("route", ["export", "download-grant"])
def test_export_past_the_import_caps_is_409_and_audits_denied(
    route: str, files: dict[str, bytes], reason: str
) -> None:
    # The import reads at most so many members, the descriptor among them, and
    # so many decompressed bytes, so a zip past either is refused before any
    # byte is sent, rather than written for its own import to refuse (issue
    # #4988). Small caps are injected: 2 members and 4 KiB. The grant's
    # pre-flight answers what the export would, and a HEAD probe records nothing.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    uow = ServersFakeUnitOfWork()
    uow.servers.seed(server)
    store = FakeFileStore()
    store.files.update(files)
    caps = {"max_entries": 2, "max_decompressed_bytes": 4096}
    recorder = RecordingAuditRecorder()
    if route == "export":
        export = ExportServer(
            uow=uow, clock=ServersFakeClock(_NOW), file_store=store, **caps
        )
        app = _app(member=True, allow=True, export=export, recorder=recorder)
    else:
        resolve = ResolveServerExport(
            uow=uow, clock=ServersFakeClock(_NOW), file_store=store, **caps
        )
        app = _app(member=True, allow=True, resolve_export=resolve, recorder=recorder)
    client = _client(app)
    if route == "export":
        probe = client.head(_export_url(community, server.id.value), headers=_bearer())
        assert probe.status_code == 409
        assert recorder.events == []
        resp = client.get(_export_url(community, server.id.value), headers=_bearer())
    else:
        resp = _mint(client, community, server.id.value)
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["reason"] == reason
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.SERVER_EXPORT, Outcome.DENIED)
    ]


@pytest.mark.parametrize("route", ["export", "download-grant"])
def test_export_of_more_schedules_than_the_import_takes_is_409_and_audits_denied(
    route: str,
) -> None:
    # The import re-creates at most 1,000 schedules, so a server with more is
    # refused before any byte is sent, rather than exported for its own import
    # to refuse (issue #4988). The grant's pre-flight answers what the export
    # would, and a HEAD probe records nothing.
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    uow = ServersFakeUnitOfWork()
    uow.servers.seed(server)
    for i in range(1001):
        uow.schedules.seed(
            Schedule(
                id=ScheduleId.new(),
                server_id=server.id,
                name=f"restart {i}",
                action=ScheduleAction.RESTART,
                cadence=Cadence.from_cron("0 4 * * *"),
                enabled=False,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
    store = FakeFileStore()
    recorder = RecordingAuditRecorder()
    if route == "export":
        export = ExportServer(uow=uow, clock=ServersFakeClock(_NOW), file_store=store)
        app = _app(member=True, allow=True, export=export, recorder=recorder)
    else:
        resolve = ResolveServerExport(
            uow=uow, clock=ServersFakeClock(_NOW), file_store=store
        )
        app = _app(member=True, allow=True, resolve_export=resolve, recorder=recorder)
    client = _client(app)
    if route == "export":
        probe = client.head(_export_url(community, server.id.value), headers=_bearer())
        assert probe.status_code == 409
        assert recorder.events == []
        resp = client.get(_export_url(community, server.id.value), headers=_bearer())
    else:
        resp = _mint(client, community, server.id.value)
    assert resp.status_code == 409
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json()["reason"] == "export_too_many_schedules"
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.SERVER_EXPORT, Outcome.DENIED)
    ]


class _AllButScheduleRead(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return operation.value != "schedule:read"


@pytest.mark.parametrize("reads_schedules", [True, False])
def test_export_carries_schedules_only_for_a_holder_of_schedule_read(
    reads_schedules: bool,
) -> None:
    # A schedule carries console commands and warning text, which the schedule
    # routes show only behind schedule:read, and the file:read an export needs
    # does not imply it. So the grant's pre-flight and the download it redeems
    # write the schedules only for a caller who holds it too (issue #4988).
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    uow = ServersFakeUnitOfWork()
    uow.servers.seed(server)
    uow.schedules.seed(
        Schedule(
            id=ScheduleId.new(),
            server_id=server.id,
            name="greet",
            action=ScheduleAction.COMMAND,
            cadence=Cadence.from_cron("0 4 * * *"),
            enabled=True,
            created_at=_NOW,
            updated_at=_NOW,
            command="say hello",
        )
    )
    store = FakeFileStore()
    app = _app(
        member=True,
        allow=True,
        export=ExportServer(uow=uow, clock=ServersFakeClock(_NOW), file_store=store),
        resolve_export=ResolveServerExport(
            uow=uow, clock=ServersFakeClock(_NOW), file_store=store
        ),
    )
    if not reads_schedules:
        cast(FastAPI, app).dependency_overrides[get_permission_checker] = (
            _AllButScheduleRead
        )
    client = _client(app)
    minted = _mint(client, community, server.id.value)
    assert minted.status_code == 200

    resp = client.get(minted.json()["download_url"])

    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        metadata = json.loads(zf.read(EXPORT_METADATA_FILENAME))
    if reads_schedules:
        assert [entry["command"] for entry in metadata["schedules"]] == ["say hello"]
    else:
        assert "schedules" not in metadata


def test_export_without_any_credential_is_401() -> None:
    app = _app(member=True, allow=True, export=_FakeExport())
    client = _client(app)
    resp = client.get(_export_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 401


# --- export download grants (issue #2352) ----------------------------------


def _mint(
    client: TestClient, community: uuid.UUID, server: uuid.UUID
) -> httpx2.Response:
    return client.post(
        f"{_export_url(community, server)}/download-grant", headers=_bearer()
    )


def test_non_member_gets_404_on_export_download_grant() -> None:
    app = _app(member=False, allow=True, resolve_export=_FakeResolveExport())
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4()).status_code == 404


def test_member_without_permission_gets_403_on_export_download_grant() -> None:
    app = _app(member=True, allow=False, resolve_export=_FakeResolveExport())
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4()).status_code == 403


def test_export_download_grant_for_unknown_server_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        resolve_export=_FakeResolveExport(error=ServerNotFoundError("x")),
    )
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4()).status_code == 404


def test_export_download_grant_for_a_running_server_is_409_and_audits_denied() -> None:
    # The common export failure, not a race: without this pre-flight the WebUI
    # would save the problem+json under MyServer.zip (issue #2352).
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        resolve_export=_FakeResolveExport(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = _mint(client, uuid.uuid4(), uuid.uuid4())
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"
    # The denied row the download would have recorded: minting first must not
    # delete denied-export visibility from the audit log.
    assert [e.operation for e in recorder.events] == [ops.SERVER_EXPORT]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_export_download_grant_response_is_not_cached_and_reports_expiry() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, resolve_export=_FakeResolveExport())
    client = _client(app)
    resp = _mint(client, community, server)
    assert resp.status_code == 200
    # A URL that carries a credential must never sit in a shared cache.
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["download_url"].startswith(f"{_export_url(community, server)}?grant=")
    assert body["expires_at"] == (
        _NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS)
    ).isoformat().replace("+00:00", "Z")


def test_minting_an_export_grant_records_no_audit_event() -> None:
    # Bytes leave the system at redemption, not at issuance (issue #2352).
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True, allow=True, resolve_export=_FakeResolveExport(), recorder=recorder
    )
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4()).status_code == 200
    assert recorder.events == []


def test_minted_export_url_downloads_without_an_authorization_header() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        export=_FakeExport(chunks=[b"zip-bytes"]),
        resolve_export=_FakeResolveExport(),
        recorder=recorder,
    )
    client = _client(app)
    url = _mint(client, community, server).json()["download_url"]

    resp = client.get(url)

    assert resp.status_code == 200
    assert resp.content == b"zip-bytes"
    assert resp.headers["content-type"] == "application/zip"
    # Exactly one audit row, at redemption, with the grant's subject as actor.
    assert [e.operation for e in recorder.events] == [ops.SERVER_EXPORT]
    assert recorder.events[0].actor_id == _user.id.value


def _export_grant_url(community: uuid.UUID, server: uuid.UUID, *, subject: User) -> str:
    issued = _tokens.issue_download_grant(
        subject.id, export_download_grant_resource(community, server)
    )
    return f"{_export_url(community, server)}?grant={issued.token}"


def test_export_grant_redeemed_download_matches_the_bearer_response() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport(chunks=[b"zip-bytes"]))
    client = _client(app)

    with_bearer = client.get(_export_url(community, server), headers=_bearer())
    with_grant = client.get(_export_grant_url(community, server, subject=_user))

    assert with_grant.status_code == with_bearer.status_code == 200
    assert with_grant.content == with_bearer.content
    assert with_grant.headers["content-type"] == with_bearer.headers["content-type"]


def test_export_grant_is_rejected_after_its_ttl() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport())
    client = _client(app)
    url = _export_grant_url(community, server, subject=_user)

    _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))

    assert client.get(url).status_code == 401


def test_export_grant_is_rejected_under_another_server_or_community() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport())
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, export_download_grant_resource(community, server)
    )

    other_server = client.get(
        f"{_export_url(community, uuid.uuid4())}?grant={issued.token}"
    )
    other_community = client.get(
        f"{_export_url(uuid.uuid4(), server)}?grant={issued.token}"
    )

    assert other_server.status_code == 401
    assert other_community.status_code == 401


def test_export_grant_is_not_accepted_as_a_bearer_token() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport())
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, export_download_grant_resource(community, server)
    )

    resp = client.get(
        _export_url(community, server),
        headers={"Authorization": f"Bearer {issued.token}"},
    )

    assert resp.status_code == 401


def test_access_token_is_not_accepted_as_an_export_grant() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport())
    client = _client(app)
    access = _tokens.issue_access_token(_user.id)

    resp = client.get(f"{_export_url(community, server)}?grant={access}")

    assert resp.status_code == 401


def test_export_grant_loses_to_a_permission_revoked_after_issuance() -> None:
    # The grant proves identity, never authority: authorization is decided afresh.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=False, export=_FakeExport())
    client = _client(app)

    resp = client.get(_export_grant_url(community, server, subject=_user))

    assert resp.status_code == 403


def test_export_grant_loses_to_a_membership_removed_after_issuance() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=False, allow=True, export=_FakeExport())
    client = _client(app)

    resp = client.get(_export_grant_url(community, server, subject=_user))

    assert resp.status_code == 404


def test_export_grant_for_a_deactivated_subject_is_rejected() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True, allow=True, subject=make_user(active=False), export=_FakeExport()
    )
    client = _client(app)

    resp = client.get(_export_grant_url(community, server, subject=_user))

    assert resp.status_code == 401


# --- the export download cookie (issue #2373) -------------------------------
#
# The export shares one mechanism with the backup and file downloads
# (``require_download_access`` + ``download_cookie``), which is where the property
# matrix is pinned (test_backup_endpoints.py). What is per-route here is the Path
# scope and that the retry of *this* URL resumes.


def _export_cookie_header(community: uuid.UUID, server: uuid.UUID) -> dict[str, str]:
    value = _tokens.issue_download_cookie(
        _user.id, export_download_grant_resource(community, server)
    )
    return {"Cookie": f"{DOWNLOAD_COOKIE_NAME}={value}"}


def test_export_grant_redemption_sets_a_path_scoped_cookie() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport(chunks=[b"zip-bytes"]))
    client = _client(app)

    resp = client.get(_export_grant_url(community, server, subject=_user))

    assert resp.status_code == 200
    cookie = next(
        h
        for h in resp.headers.get_list("set-cookie")
        if h.startswith(f"{DOWNLOAD_COOKIE_NAME}=")
    )
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=strict" in cookie
    assert f"Path={_export_url(community, server)}" in cookie
    # RFC 6265 Section 3 leaves a Set-Cookie response cacheable, so without this
    # header a shared cache could replay the credential to a second client.
    assert resp.headers["cache-control"] == "no-store"


def test_expired_export_grant_is_retried_with_the_cookie() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport(chunks=[b"zip-bytes"]))
    client = _client(app)
    url = _export_grant_url(community, server, subject=_user)

    _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))

    assert client.get(url).status_code == 401
    resumed = client.get(url, headers=_export_cookie_header(community, server))
    assert resumed.status_code == 200
    assert resumed.content == b"zip-bytes"


def test_export_cookie_is_rejected_under_another_server_or_community() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport())
    client = _client(app)
    headers = _export_cookie_header(community, server)

    other_server = client.get(_export_url(community, uuid.uuid4()), headers=headers)
    other_community = client.get(_export_url(uuid.uuid4(), server), headers=headers)

    assert other_server.status_code == 401
    assert other_community.status_code == 401


def test_an_unsettled_export_mints_no_cookie() -> None:
    # The 409 the export's precondition raises: no credential for a ZIP that was
    # never served.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        export=_FakeExport(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)

    resp = client.get(_export_grant_url(community, server, subject=_user))

    assert resp.status_code == 409
    assert not any(
        h.startswith(f"{DOWNLOAD_COOKIE_NAME}=")
        for h in resp.headers.get_list("set-cookie")
    )


# --- Cache-Control on the served export (issue #2491) ----------------------


def test_export_download_declares_no_store_under_every_credential() -> None:
    # The header belongs to the response being a per-user body, not to the
    # credential that fetched it. A cookie-authenticated request in particular
    # carries no Authorization, so RFC 9111 Section 3.5's default protection from
    # shared caches does not cover it.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport(chunks=[b"zip-bytes"]))
    client = _client(app)

    with_bearer = client.get(_export_url(community, server), headers=_bearer())
    with_cookie = client.get(
        _export_url(community, server),
        headers=_export_cookie_header(community, server),
    )
    # Last, because redeeming a grant mints the cookie into the client's jar.
    with_grant = client.get(_export_grant_url(community, server, subject=_user))

    for resp in (with_bearer, with_cookie, with_grant):
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"


# --- the HEAD probe (issue #2383) ------------------------------------------
#
# A download client asks HEAD first, to learn what the transfer would be before
# starting it. Per credential, like the Cache-Control section above: the gate is
# what a future auth change could silently drop a route from.


def test_export_head_answers_the_gets_headers_under_every_credential() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, export=_FakeExport(chunks=[b"zip-bytes"]))
    client = _client(app)
    url = _export_url(community, server)
    cookie = _export_cookie_header(community, server)
    # Last, because redeeming a grant mints the cookie into the client's jar.
    grant_url = _export_grant_url(community, server, subject=_user)

    probes = [
        client.head(url, headers=_bearer()),
        client.head(url, headers=cookie),
        client.head(grant_url),
    ]
    served = client.get(url, headers=_bearer())

    for resp in probes:
        assert resp.status_code == served.status_code == 200
        # A HEAD carries the GET's headers and none of its bytes.
        assert resp.content == b""
        for name in ("content-type", "content-disposition", "cache-control"):
            assert resp.headers[name] == served.headers[name], name
        # The zip is built incrementally, so the GET declares no length; a probe
        # that answered "0" would tell the client the export is empty.
        assert "content-length" not in resp.headers


def test_export_head_neither_builds_the_zip_nor_records_an_export() -> None:
    # Returning the right headers is easy; doing it without walking the working
    # set is the point of the probe (issue #2383). And a probe is not an export,
    # so it records nothing: an audited HEAD would inflate the server:export count.
    community, server = uuid.uuid4(), uuid.uuid4()
    export = _FakeExport(chunks=[b"zip-bytes"])
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, export=export, recorder=recorder)
    client = _client(app)

    resp = client.head(_export_url(community, server), headers=_bearer())

    assert resp.status_code == 200
    assert export.stream_started is False
    assert recorder.events == []


def test_export_head_of_a_running_server_is_409_and_records_nothing() -> None:
    # The GET records server:export DENIED here; the probe does not, for the same
    # reason it does not record a success — it is not an export attempt.
    community, server = uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        export=_FakeExport(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)

    resp = client.head(_export_url(community, server), headers=_bearer())

    assert resp.status_code == 409
    assert recorder.events == []


def _export_credential(
    kind: str, community: uuid.UUID, server: uuid.UUID
) -> tuple[str, dict[str, str]]:
    """The export URL and headers for one of the three credential transports."""

    if kind == "bearer":
        return _export_url(community, server), _bearer()
    if kind == "cookie":
        return _export_url(community, server), _export_cookie_header(community, server)
    return _export_grant_url(community, server, subject=_user), {}


@pytest.mark.parametrize("kind", ["bearer", "cookie", "grant"])
@pytest.mark.parametrize(
    ("member", "allow", "error", "expected"),
    [
        (True, True, None, 200),
        (False, True, None, 404),
        (True, False, None, 403),
        (True, True, ServerNotFoundError("x"), 404),
        (True, True, ServerFilesUnsettledError("x"), 409),
    ],
)
def test_export_head_is_answered_exactly_like_the_get(
    kind: str, member: bool, allow: bool, error: Exception | None, expected: int
) -> None:
    # A HEAD that skipped or weakened a check would be a security defect, not a
    # convenience gap. Every credential must be refused on the probe exactly
    # where it is refused on the export.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=member, allow=allow, export=_FakeExport(error=error))
    url, headers = _export_credential(kind, community, server)

    probed = _client(app).head(url, headers=headers)
    served = _client(app).get(url, headers=headers)

    assert probed.status_code == served.status_code == expected


def test_export_head_without_credentials_is_401() -> None:
    app = _app(member=True, allow=True, export=_FakeExport())
    client = _client(app)

    resp = client.head(_export_url(uuid.uuid4(), uuid.uuid4()))

    assert resp.status_code == 401


# --- the zip stream is begun before the headers (issue #3317) ---------------


class _UnlistableFileStore(FakeFileStore):
    """A store whose listing fails, as the zip's first store call then would."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    async def list_dir(
        self, *, community_id: ServersCommunityId, server_id: ServerId, rel_path: str
    ) -> list[FileEntry]:
        raise self._error


@pytest.mark.parametrize("route", ["export", "export-count", "download-grant"])
@pytest.mark.parametrize(
    ("stream_error", "expected"),
    [
        (ServerFileNotFoundError("x"), (404, "not_found")),
        (ServerFileStorageUnavailableError("x"), (503, "storage_unavailable")),
    ],
)
def test_export_whose_store_fails_on_open_answers_a_status(
    route: str, stream_error: Exception, expected: tuple[int, str]
) -> None:
    """The zip pins the working set and lists it on its first iteration. That
    used to run after the 200 was sent, so a store that failed there was an
    aborted 200 rather than a status the client could act on. The grant's
    pre-flight lists the working-set root too, so the mint answers the same
    status and issues no grant (issue #4758). The export counts the zip's
    members before its stream exists, a listing too, and answers the same
    status when that fails (issue #4988)."""

    recorder = RecordingAuditRecorder()
    community = uuid.uuid4()
    server = _server_entity(community_id=community)
    if route.startswith("export"):
        if route == "export":
            export: _FakeExport | ExportServer = _FakeExport(stream_error=stream_error)
        else:
            uow = ServersFakeUnitOfWork()
            uow.servers.seed(server)
            export = ExportServer(
                uow=uow,
                clock=ServersFakeClock(_NOW),
                file_store=_UnlistableFileStore(stream_error),
            )
        app = _app(member=True, allow=True, export=export, recorder=recorder)
        resp = _client(app).get(
            _export_url(community, server.id.value), headers=_bearer()
        )
    else:
        uow = ServersFakeUnitOfWork()
        uow.servers.seed(server)
        resolve = ResolveServerExport(
            uow=uow,
            clock=ServersFakeClock(_NOW),
            file_store=_UnlistableFileStore(stream_error),
        )
        app = _app(member=True, allow=True, resolve_export=resolve, recorder=recorder)
        resp = _mint(_client(app), community, server.id.value)

    assert (resp.status_code, resp.json()["reason"]) == expected
    # Nothing left the system, so no export is recorded.
    assert recorder.events == []


# --- import ----------------------------------------------------------------


def test_non_member_gets_404_on_import() -> None:
    app = _app(member=False, allow=True, import_=_FakeImport())
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_import() -> None:
    app = _app(member=True, allow=False, import_=_FakeImport())
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 403


def test_import_creates_server_and_audits() -> None:
    community = uuid.uuid4()
    recorder = RecordingAuditRecorder()
    use_case = _FakeImport(result=_server_entity(community_id=community))
    app = _app(member=True, allow=True, import_=use_case, recorder=recorder)
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{community}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "imported"
    assert body["game_port"] == 25565
    # The name comes from the request form, not the metadata.
    assert use_case.calls[0]["name"] == "imported"
    assert [e.operation for e in recorder.events] == [ops.SERVER_IMPORT]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_import_invalid_metadata_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=InvalidExportMetadataError("bad")),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_export_metadata"


def test_import_unreadable_archive_is_422_invalid_archive() -> None:
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=UnreadableArchiveError("server.zip")),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"


@pytest.mark.parametrize("content", _UNREADABLE_IMPORTS)
def test_import_of_an_unreadable_archive_is_422_and_creates_nothing(
    content: bytes,
) -> None:
    # The real ImportServer behind the route (issue #3769): the zip reader's own
    # exception used to escape as a 500 internal_error.
    uow = ServersFakeUnitOfWork()
    file_store = FakeFileStore()
    app = _app(
        member=True,
        allow=True,
        import_=ImportServer(
            create_server=CreateServer(
                uow=uow,
                clock=ServersFakeClock(_NOW),
                version_validator=FakeVersionValidator(),
                file_store=file_store,
                port_range=PortRange(start=25565, end=25664),
            ),
            file_store=file_store,
            calculator=CronsimNextRunCalculator(),
        ),
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={"file": ("server.zip", content, "application/zip")},
        data={"name": "imported"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert uow.servers.by_id == {}
    assert file_store.files == {}


def _export_zip(**overrides: object) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        zf.writestr(
            EXPORT_METADATA_FILENAME,
            json.dumps(
                {
                    "format": EXPORT_FORMAT_VERSION,
                    "name": "exported-name",
                    "mc_edition": "java",
                    "mc_version": "1.21.1",
                    "server_type": "vanilla",
                    "exported_at": _NOW.isoformat(),
                    **overrides,
                }
            ),
        )
    return buf.getvalue()


def _real_import(uow: ServersFakeUnitOfWork, file_store: FileStore) -> ImportServer:
    return ImportServer(
        create_server=CreateServer(
            uow=uow,
            clock=ServersFakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=file_store,
            port_range=PortRange(start=25565, end=25664),
        ),
        file_store=file_store,
        calculator=CronsimNextRunCalculator(),
    )


def _plain_zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _post_archive(app: object, archive: bytes, **fields: str) -> httpx2.Response:
    return _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={"file": ("server.zip", archive, "application/zip")},
        data={"name": "imported", **fields},
    )


def test_import_of_a_server_folder_given_its_type_and_version_is_201() -> None:
    # A ZIP of a server folder from another host has no export_metadata.json:
    # the request names its type and version (issue #4988). Its jars get rows
    # from their own bytes, as a restore gives them.
    uow, file_store = ServersFakeUnitOfWork(), FakeFileStore()
    jar = _fabric_jar("fabric-api")
    archive = _plain_zip(
        {
            "server.properties": b"server-port=1\nenable-rcon=false\nmotd=hi\n",
            "world/level.dat": b"level",
            "config/fabric.toml": b"x=1",
            "mods/fabric-api.jar": jar,
        }
    )
    app = _app(member=True, allow=True, import_=_real_import(uow, file_store))

    resp = _post_archive(app, archive, server_type="fabric", mc_version="1.21.1")

    assert resp.status_code == 201
    body = resp.json()
    assert (body["server_type"], body["mc_version"]) == ("fabric", "1.21.1")
    assert file_store.files["world/level.dat"] == b"level"
    assert file_store.files["config/fabric.toml"] == b"x=1"
    assert file_store.files["mods/fabric-api.jar"] == jar
    props = dict(
        line.split("=", 1)
        for line in file_store.files["server.properties"].decode().splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert props["server-port"] == str(body["game_port"])
    assert props["enable-rcon"] == "true"
    assert props["rcon.port"] == "25575"
    assert props["motd"] == "hi"
    rows = [
        (row.server_id.value, row.rel_path, row.mod_identifier)
        for row in uow.plugins.by_id.values()
    ]
    assert rows == [(uuid.UUID(body["id"]), "mods/fabric-api.jar", "fabric-api")]


@pytest.mark.parametrize(
    "members",
    [
        {"readme.txt": b"hello"},
        # Two folders: neither is the server's.
        {"a/server.properties": b"motd=a", "b/level.dat": b"level"},
        # The server one folder further down.
        {"backup/survival/server.properties": b"motd=hi"},
    ],
)
def test_import_of_neither_a_server_folder_nor_a_world_is_422_and_creates_nothing(
    members: dict[str, bytes],
) -> None:
    uow, file_store = ServersFakeUnitOfWork(), FakeFileStore()
    app = _app(member=True, allow=True, import_=_real_import(uow, file_store))

    resp = _post_archive(
        app, _plain_zip(members), server_type="vanilla", mc_version="1.21.1"
    )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "unrecognized_archive_layout"
    assert uow.servers.by_id == {}
    assert file_store.files == {}


@pytest.mark.parametrize(
    ("member", "reason"),
    [
        ("survival/server.properties/x", "platform_managed_path"),
        ("survival/.mcsd_generation", "reserved_name"),
        ("survival/.mcsd_generation-old/a", "reserved_name"),
        # A directory entry alone is written nowhere, and refused all the same.
        ("survival/.mcsd_generation/", "reserved_name"),
    ],
)
@pytest.mark.parametrize("export", [False, True], ids=["foreign", "export"])
def test_import_judges_each_member_at_the_path_it_is_written_at(
    member: str, reason: str, export: bool
) -> None:
    # Issue #4988: the import reads the server from the archive's single
    # top-level folder, so each guard judges a member's path below it, the one
    # the publish writes, never the archive's name for it.
    uow, file_store = ServersFakeUnitOfWork(), FakeFileStore()
    members = {"survival/server.properties": b"motd=hi", member: b""}
    fields: dict[str, str] = {"server_type": "vanilla", "mc_version": "1.21.1"}
    if export:
        with zipfile.ZipFile(io.BytesIO(_export_zip())) as zf:
            members["survival/export_metadata.json"] = zf.read(EXPORT_METADATA_FILENAME)
        fields = {}
    app = _app(member=True, allow=True, import_=_real_import(uow, file_store))

    resp = _post_archive(app, _plain_zip(members), **fields)

    assert resp.status_code == 422
    assert resp.json()["reason"] == reason
    assert uow.servers.by_id == {}
    assert file_store.files == {}


@pytest.mark.parametrize("member", ["world/a\x01b", "a\x7fb"])
def test_import_of_a_member_no_path_may_name_is_422_and_creates_nothing(
    member: str,
) -> None:
    # A C0 or DEL character passes the zip-slip check and the member-name rule,
    # but no write can name it, so it used to fail the publish after the row had
    # committed, leaving the row and the files written before it (issue #4008).
    uow, file_store = ServersFakeUnitOfWork(), FakeFileStore()
    archive = io.BytesIO(_export_zip())
    with zipfile.ZipFile(archive, mode="a") as zf:
        zf.writestr("a.txt", b"A")
        zf.writestr(member, b"X")
    app = _app(member=True, allow=True, import_=_real_import(uow, file_store))

    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={"file": ("server.zip", archive.getvalue(), "application/zip")},
        data={"name": "imported"},
    )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert uow.servers.by_id == {}
    assert file_store.files == {}


@pytest.mark.parametrize(
    "members",
    [("a", "a/b"), ("a/b", "a"), ("./a", "a-b", "a//b/c")],
)
@pytest.mark.parametrize("backend", ["fs", "object"])
def test_import_of_a_path_both_file_and_directory_is_422_and_creates_nothing(
    backend: str, members: tuple[str, ...], tmp_path: Path
) -> None:
    # One path cannot be a file and a directory. Such an archive used to pass the
    # dry run, and then the fs backend failed the publish after the row had
    # committed while the object backend stored both (issue #4255).
    s3 = FakeS3Store()
    storage = (
        FsStorage(tmp_path, version_retention=10)
        if backend == "fs"
        else ObjectStorage(fake_s3_factory(s3), version_retention=10)
    )
    uow = ServersFakeUnitOfWork()
    archive = io.BytesIO(_export_zip())
    with zipfile.ZipFile(archive, mode="a") as zf:
        for member in members:
            zf.writestr(member, b"X")
    app = _app(
        member=True,
        allow=True,
        import_=_real_import(uow, StorageFileStoreAdapter(storage=storage)),
    )

    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={"file": ("server.zip", archive.getvalue(), "application/zip")},
        data={"name": "imported"},
    )

    assert uow.servers.by_id == {}
    assert s3.objects == {}
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []
    assert (resp.status_code, resp.json()["reason"]) == (422, "invalid_archive")


def test_import_answers_a_finished_creation() -> None:
    # Issue #4065: the import's row is created unfinished and ends its creation
    # once the archive is published; the 201 is the server as it then stands.
    app = _app(
        member=True,
        allow=True,
        import_=_real_import(ServersFakeUnitOfWork(), FakeFileStore()),
    )
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={"file": ("server.zip", _export_zip(), "application/zip")},
        data={"name": "imported"},
    )
    assert resp.status_code == 201
    assert resp.json()["creation_incomplete"] is False


def test_import_refuses_the_name_before_taking_a_slot_or_reading_the_body() -> None:
    # The name is checked first (issue #3988): a request it refuses neither
    # waits for an archive-upload slot nor reaches the use case, which is what
    # reads the body (issue #3365).
    use_case = _FakeImport(result=_server_entity(community_id=uuid.uuid4()))
    admission = ArchiveUploadAdmission(limit=1)
    app = _app(member=True, allow=True, import_=use_case)
    _with_admission(app, admission)

    with admission.slot():
        resp = post_raw_upload(
            _client(app),
            f"/api/communities/{uuid.uuid4()}/servers/import",
            b'"server.zip"',
            fields={"name": b"a\x00b"},
            content=_export_zip(),
        )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_server_name"
    assert use_case.calls == []


def test_import_with_an_unsafe_plugin_entry_is_422_invalid_export_metadata() -> None:
    # A plugin entry whose rel_path is no safe relative path is the archive's
    # metadata at fault, not one of its members (issue #3988).
    uow = ServersFakeUnitOfWork()
    file_store = FakeFileStore()
    app = _app(member=True, allow=True, import_=_real_import(uow, file_store))
    plugin = {
        "rel_path": "../escape.jar",
        "filename": "escape.jar",
        "display_name": "Escape",
    }
    # A server type with a content directory, so the rel_path is what is refused.
    archive = _export_zip(server_type="fabric", plugins=[plugin])
    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={"file": ("server.zip", archive, "application/zip")},
        data={"name": "imported"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_export_metadata"
    assert uow.servers.by_id == {}
    assert file_store.files == {}


# The ``name`` form field names the imported server, so it is refused as a
# create's name is: a control character or a lone surrogate (issue #3957).
@pytest.mark.parametrize(
    ("name", "charset", "reason"),
    [
        pytest.param(b"a\x00b", None, "invalid_server_name", id="nul"),
        pytest.param(b"a\nb", None, "invalid_server_name", id="lf"),
        pytest.param(b"a\x1b[2Jb", None, "invalid_server_name", id="esc"),
        # A name is at most 100 characters (issue #3915).
        pytest.param(b"a" * 101, None, "invalid_server_name", id="101-characters"),
        # A declared charset decodes a lone surrogate. The field's
        # ``min_length`` check refuses it as ``string_unicode`` first.
        pytest.param(b"a+2AA-b", "utf-7", "validation_error", id="lone-surrogate"),
    ],
)
def test_import_refuses_a_server_name(
    name: bytes, charset: str | None, reason: str
) -> None:
    uow = ServersFakeUnitOfWork()
    file_store = FakeFileStore()
    app = _app(
        member=True,
        allow=True,
        import_=ImportServer(
            create_server=CreateServer(
                uow=uow,
                clock=ServersFakeClock(_NOW),
                version_validator=FakeVersionValidator(),
                file_store=file_store,
                port_range=PortRange(start=25565, end=25664),
            ),
            file_store=file_store,
            calculator=CronsimNextRunCalculator(),
        ),
    )
    resp = post_raw_upload(
        _client(app),
        f"/api/communities/{uuid.uuid4()}/servers/import",
        b'"server.zip"',
        fields={"name": name},
        charset=charset,
        content=_export_zip(),
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == reason
    assert uow.servers.by_id == {}
    assert file_store.files == {}


def test_import_name_conflict_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=ServerNameAlreadyExistsError("imported")),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_name_exists"


def test_import_into_a_concurrently_deleted_community_is_404() -> None:
    # issue #2940: import composes CreateServer, so it stages the same server row
    # and reaches the same commit-time fk_server_community_id_community. A racer
    # deleting the community between the authorization gate's membership read and
    # that commit gets the 404 the gate itself raises a moment earlier.
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(
            error=CommunityNotFoundError("fk_server_community_id_community")
        ),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 404
    assert resp.json()["reason"] == "not_found"


def test_import_racing_a_taken_game_port_is_409() -> None:
    # issue #3022: import composes CreateServer with an AUTO-assigned game port,
    # chosen from a taken-set read inside the transaction and committed later, so
    # a racer taking that port in between violates uq_server_game_port and the
    # seam hands the route PortAlreadyTakenError. The client picked no port, but
    # the answer is still create's 409: create's own auto-assign path reaches this
    # identical commit-time race and answers 409 there, and a retry lands on a
    # different free port. 503 would claim the deployment is out of ports, which
    # is what port_range_exhausted already means.
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=PortAlreadyTakenError("uq_server_game_port")),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "port_taken"


def test_import_racing_a_taken_slug_is_409() -> None:
    # issue #3022: the same window one constraint over. The slug is auto-generated
    # against a taken-set read and committed later, so a racer taking it violates
    # uq_server_slug -> SlugAlreadyTakenError, and the same reasoning gives the
    # same 409 the create route answers.
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=SlugAlreadyTakenError("uq_server_slug")),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "slug_taken"


def test_import_slug_exhausted_is_503() -> None:
    # issue #3022, from the audit of every typed error CreateServer can raise on
    # this path rather than from the issue title: import ALWAYS auto-generates its
    # slug, so generate_slug's retry budget is reachable here exactly as it is on
    # create. A degenerate uniqueness state is transient capacity the caller
    # retries, not a client-state conflict -- 503, create's mapping.
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=SlugExhaustedError()),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "slug_exhausted"


def test_import_oversized_is_413() -> None:
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=FileTooLargeError("9999")),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 413


class _FailingWorldWriteStore(FakeFileStore):
    """Takes create's seed writes, then fails publishing the archive's world."""

    async def write_file(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        rel_path: str,
        content: bytes | BinaryIO,
        origin: VersionOrigin | None = None,
    ) -> None:
        if rel_path.startswith("world/"):
            raise RuntimeError("forced storage write failure")
        await super().write_file(
            community_id=community_id,
            server_id=server_id,
            rel_path=rel_path,
            content=content,
            origin=origin,
        )


def test_import_seed_failure_is_503_and_audits_the_committed_row() -> None:
    # The archive is published after the row commits (issue #274), so the server
    # exists despite the 503. That change stands, so it is audited as a success
    # (issue #3483).
    community = uuid.uuid4()
    uow = ServersFakeUnitOfWork()
    file_store = _FailingWorldWriteStore()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        import_=ImportServer(
            create_server=CreateServer(
                uow=uow,
                clock=ServersFakeClock(_NOW),
                version_validator=FakeVersionValidator(),
                file_store=file_store,
                port_range=PortRange(start=25565, end=25664),
            ),
            file_store=file_store,
            calculator=CronsimNextRunCalculator(),
        ),
        recorder=recorder,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        zf.writestr(
            EXPORT_METADATA_FILENAME,
            json.dumps(
                {
                    "format": EXPORT_FORMAT_VERSION,
                    "name": "exported-name",
                    "mc_edition": "java",
                    "mc_version": "1.21.1",
                    "server_type": "vanilla",
                    "exported_at": _NOW.isoformat(),
                }
            ),
        )
        zf.writestr("world/level.dat", b"level")
    resp = _client(app).post(
        f"/api/communities/{community}/servers/import",
        files={"file": ("server.zip", buf.getvalue(), "application/zip")},
        data={"name": "imported"},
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
            ops.SERVER_IMPORT,
            Outcome.SUCCESS,
            community,
            ops.TARGET_SERVER,
            server_id.value,
        )
    ]
    assert recorder.events[0].actor_id == _user.id.value


async def _spool_on_a_full_disk(_self: UploadFile, _data: bytes) -> None:
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _spill_on_a_full_disk() -> ArchiveSpill:
    # A real buffered file whose every write fails with ENOSPC, so the spill's
    # own flush and close meet the full disk too.
    return ArchiveSpill(_file=open("/dev/full", "w+b"))  # noqa: SIM115


@pytest.mark.parametrize(
    ("target", "name", "full"),
    [
        pytest.param(UploadFile, "write", _spool_on_a_full_disk, id="upload-spool"),
        pytest.param(
            export_import, "ArchiveSpill", _spill_on_a_full_disk, id="member-spill"
        ),
    ],
)
def test_an_import_that_fills_the_disk_is_507_and_logs_enospc(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    name: str,
    full: object,
) -> None:
    # Issue #5056: the upload's spool answered 400 bad_request with no errno
    # logged, and the members' spill 500 internal_error.
    uow, file_store = ServersFakeUnitOfWork(), FakeFileStore()
    app = _app(member=True, allow=True, import_=_real_import(uow, file_store))
    monkeypatch.setattr(target, name, full)
    caplog.set_level(logging.WARNING)

    resp = _post_archive(app, _export_zip())

    assert resp.status_code == 507
    assert resp.json()["reason"] == "insufficient_storage"
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "ENOSPC" in record.getMessage()
    assert tempfile.gettempdir() in record.getMessage()
    assert uow.servers.by_id == {}
    assert file_store.files == {}


class _ClientJarRemovalOutageStore(FakeFileStore):
    """A store that is down when a client-only jar is removed from it."""

    async def delete_file(
        self,
        *,
        community_id: ServersCommunityId,
        server_id: ServerId,
        rel_path: str,
        origin: VersionOrigin | None = None,
    ) -> None:
        raise ServerFileStorageUnavailableError(rel_path)


def test_import_whose_client_only_jar_removal_fails_is_503_and_audited() -> None:
    # Issue #4988: the reconcile that gives the jars of an archive from
    # elsewhere their rows removes a client-only mod's jar once the plugin
    # cache holds it. A store outage there leaves a whole working set, so it is
    # the 503 the other reconcile failures answer, with the import audited, not
    # an unmapped 500.
    community = uuid.uuid4()
    uow = ServersFakeUnitOfWork()
    file_store = _ClientJarRemovalOutageStore()
    recorder = RecordingAuditRecorder()
    import_ = replace(_real_import(uow, file_store), cache=FakePluginCacheStore())
    app = _app(member=True, allow=True, import_=import_, recorder=recorder)
    archive = _plain_zip(
        {
            "server.properties": b"motd=hi\n",
            "mods/client.jar": _fabric_jar("client-mod", environment="client"),
        }
    )

    resp = _client(app).post(
        f"/api/communities/{community}/servers/import",
        files={"file": ("server.zip", archive, "application/zip")},
        data={"name": "imported", "server_type": "fabric", "mc_version": "1.21.1"},
    )

    assert (resp.status_code, resp.json()["reason"]) == (503, "seed_failed")
    [server_id] = uow.servers.by_id
    assert resp.json()["server_id"] == str(server_id.value)
    assert [(e.operation, e.target_id) for e in recorder.events] == [
        (ops.SERVER_IMPORT, server_id.value)
    ]


def test_import_whose_server_is_deleted_before_its_plugin_rows_is_503() -> None:
    # Issue #3065: once the import's lifecycle lock is lost, a delete can take it
    # and remove the server before its plugin rows are re-created. The re-read
    # then finds no row, which is one more failure after the row's commit: the
    # 503 the others answer, not an unmapped 500. It names no server, as there is
    # none left to open (issue #4416).
    uow = ExitHookUnitOfWork()
    deleted: list[ServerId] = []

    def delete() -> None:
        deleted.extend(uow.servers.by_id)
        uow.servers.by_id.clear()

    # The delete lands as the block that commits the row ends.
    uow.arm(delete)
    app = _app(member=True, allow=True, import_=_real_import(uow, FakeFileStore()))
    plugin = {"rel_path": "mods/a.jar", "filename": "a.jar", "display_name": "A"}

    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={
            "file": (
                "server.zip",
                _export_zip(server_type="fabric", plugins=[plugin]),
                "application/zip",
            )
        },
        data={"name": "imported"},
    )

    assert (resp.status_code, resp.json()["reason"]) == (503, "seed_failed")
    assert len(deleted) == 1
    assert "server_id" not in resp.json()


def test_import_whose_server_is_deleted_before_its_working_set_names_no_server() -> (
    None
):
    # Issue #4416: the import loses its lifecycle lock after the row commits, and
    # a delete that took it removes the server before its working set is written.
    # The 503 names no server, as there is none left to open.
    uow = ExitHookUnitOfWork()
    deleted: list[ServerId] = []

    def delete() -> None:
        deleted.extend(uow.servers.by_id)
        uow.servers.by_id.clear()

    # The delete lands as the block that commits the row ends.
    uow.arm(delete)
    lock = FakeLifecycleLock()
    # The check before the row's commit passes; the one before the seed fails.
    lock.checks_before_loss = 1
    file_store = FakeFileStore()
    import_ = ImportServer(
        create_server=CreateServer(
            uow=uow,
            clock=ServersFakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=file_store,
            port_range=PortRange(start=25565, end=25664),
            lifecycle_lock=lock,
        ),
        file_store=file_store,
        calculator=CronsimNextRunCalculator(),
    )
    app = _app(member=True, allow=True, import_=import_)

    resp = _client(app).post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files={"file": ("server.zip", _export_zip(), "application/zip")},
        data={"name": "imported"},
    )

    assert (resp.status_code, resp.json()["reason"]) == (503, "seed_failed")
    assert len(deleted) == 1
    assert "server_id" not in resp.json()


# --- the archive's path rejections reach the wire (issue #2869) -------------
#
# The route carries the reason the use case raised, so the Web UI's switch on
# ``reason`` sees the SAME contract import gives as the five files-API doors.


def test_import_member_under_root_properties_is_422_platform_managed_path() -> None:
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(
            error=InvalidFilePathError(
                "server.properties/notes.txt", reason="platform_managed_path"
            )
        ),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_path"


def test_import_zip_slip_member_is_422_invalid_path() -> None:
    # The same handler carries the default reason, so the zip-slip rejection the
    # docstring has always promised finally answers 422 instead of an unmapped
    # 500.
    app = _app(
        member=True,
        allow=True,
        import_=_FakeImport(error=InvalidFilePathError("../escape.txt")),
    )
    client = _client(app)
    files, data = _zip_upload()
    resp = client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import",
        files=files,
        data=data,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


# --- only a few archive uploads at a time (issue #3912) --------------------
#
# The import validates on the pool the backup upload and the files extract use,
# so it counts toward their admission and is refused at once past it, before
# the body is read into memory.


def _with_admission(app: object, admission: ArchiveUploadAdmission) -> None:
    cast(FastAPI, app).dependency_overrides[get_archive_upload_admission] = lambda: (
        admission
    )


def _post_import(client: TestClient) -> httpx2.Response:
    files, data = _zip_upload()
    return client.post(
        f"/api/communities/{uuid.uuid4()}/servers/import", files=files, data=data
    )


def test_import_while_every_admission_slot_is_held_is_503_upload_busy() -> None:
    use_case = _FakeImport(result=_server_entity(community_id=uuid.uuid4()))
    admission = ArchiveUploadAdmission(limit=1)
    app = _app(member=True, allow=True, import_=use_case)
    _with_admission(app, admission)

    with admission.slot():
        resp = _post_import(_client(app))

    assert resp.status_code == 503
    assert resp.json()["reason"] == "upload_busy"
    # Nothing knows when a slot frees, so no number is invented.
    assert "Retry-After" not in resp.headers
    assert use_case.calls == []


class _SlotProbingImport(_FakeImport):
    """A fake import that records whether its request still holds a slot."""

    def __init__(
        self, admission: ArchiveUploadAdmission, *, error: Exception | None = None
    ) -> None:
        super().__init__(result=_server_entity(community_id=uuid.uuid4()), error=error)
        self._admission = admission
        self.held_a_slot: list[bool] = []

    async def __call__(
        self,
        *,
        community_id: ServersCommunityId,
        name: str,
        content: BinaryIO,
        server_type: str | None = None,
        mc_version: str | None = None,
    ) -> Server:
        try:
            with self._admission.slot():
                self.held_a_slot.append(False)
        except UploadBusyError:
            self.held_a_slot.append(True)
        return await super().__call__(
            community_id=community_id,
            name=name,
            content=content,
            server_type=server_type,
            mc_version=mc_version,
        )


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        pytest.param(None, 201, id="created"),
        pytest.param(UnreadableArchiveError("server.zip"), 422, id="refused"),
    ],
)
def test_an_import_holds_a_slot_until_it_ends(
    error: Exception | None, status_code: int
) -> None:
    admission = ArchiveUploadAdmission(limit=1)
    use_case = _SlotProbingImport(admission, error=error)
    app = _app(member=True, allow=True, import_=use_case)
    _with_admission(app, admission)

    resp = _post_import(_client(app))

    assert resp.status_code == status_code
    assert use_case.held_a_slot == [True]
    with admission.slot():  # free again
        pass


# --- an import read from its spool (issue #3365) ----------------------------
#
# The import reads the part where the request spooled it, a chunk at a time,
# and decompresses each member into one temporary file it publishes the member
# from. The route used to read the whole part into memory first, and the publish
# each member whole. The member holds random bytes, so the import is as large as
# what it holds.

_STREAMED_BYTES = 48 * 1024 * 1024
# The most the import may hold at once: a few of its 1 MiB reads, the zip
# reader's buffers, and the multipart parser's own buffer.
_STREAMED_PEAK = 12 * 1024 * 1024


async def test_an_import_is_published_from_its_spool(
    shared_app: FastAPI, body_credential: dict[str, str], tmp_path: Path
) -> None:
    community = uuid.uuid4()
    uow = ServersFakeUnitOfWork()
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path / "store"))
    import_server = ImportServer(
        create_server=CreateServer(
            uow=uow,
            clock=ServersFakeClock(_NOW),
            version_validator=FakeVersionValidator(),
            file_store=file_store,
            port_range=PortRange(start=25565, end=25664),
        ),
        file_store=file_store,
        calculator=CronsimNextRunCalculator(),
    )
    app = cast(FastAPI, _app(member=True, allow=True, import_=import_server))
    data = random.randbytes(_STREAMED_BYTES)
    payload = tmp_path / "server.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        zf.writestr(
            EXPORT_METADATA_FILENAME,
            json.dumps(
                {
                    "format": EXPORT_FORMAT_VERSION,
                    "name": "exported-name",
                    "mc_edition": "java",
                    "mc_version": "1.21.1",
                    "server_type": "vanilla",
                    "exported_at": _NOW.isoformat(),
                }
            ),
        )
        zf.writestr("world/region.bin", data)
    headers, body = multipart_from(
        payload, filename="server.zip", fields={"name": "imported"}
    )

    async with shared_app.router.lifespan_context(shared_app):
        result, peak = await traced_peak(
            _request(
                app,
                "POST",
                f"/api/communities/{community}/servers/import",
                body,
                headers={**headers, **body_credential},
            )
        )

    assert result.status == 201, result.body
    assert peak < _STREAMED_PEAK, peak
    [server_id] = uow.servers.by_id
    written = await file_store.read_file(
        community_id=ServersCommunityId(community),
        server_id=server_id,
        rel_path="world/region.bin",
    )
    assert written == data
