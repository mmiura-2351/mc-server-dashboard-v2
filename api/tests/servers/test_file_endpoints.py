"""Endpoint tests for the server-files router.

The HTTP boundary is exercised in-process via FastAPI's TestClient over faked
authorization Ports and no database, but for the per-resource grant test, which runs the
real role+grant checker. A test runs its use case faked, or the real one over fakes or
real Storage where the answer depends on it.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import errno
import io
import json
import logging
import os
import random
import tarfile
import tempfile
import uuid
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import quote

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.community.adapters.permission_checker import (
    RepositoryMembershipVisibility,
    RoleGrantPermissionChecker,
)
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
    get_delete_file,
    get_download_file,
    get_list_dir,
    get_list_file_versions,
    get_make_dir,
    get_membership_visibility,
    get_permission_checker,
    get_read_file,
    get_read_file_version,
    get_rename_file,
    get_rollback_file,
    get_search_files,
    get_token_service,
    get_upload_file,
    get_write_file,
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
from mc_server_dashboard_api.servers.adapters.author_directory import (
    IdentityAuthorDirectory,
)
from mc_server_dashboard_api.servers.adapters.file_store import StorageFileStoreAdapter
from mc_server_dashboard_api.servers.api.files import (
    MAX_EDIT_BASE64_CHARS,
    MAX_WRITE_BODY_BYTES,
)
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.export_import import (
    export_download_grant_resource,
)
from mc_server_dashboard_api.servers.application.files import (
    MAX_EDIT_BYTES,
    DeleteFile,
    DirListing,
    DownloadFile,
    ListDir,
    ListFileVersions,
    MakeDir,
    ReadFile,
    ReadFileVersion,
    RenameFile,
    RollbackFile,
    SearchFiles,
    SearchResult,
    UploadFile,
    WriteFile,
    file_download_grant_resource,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    FileAlreadyExistsError,
    FileTooLargeError,
    InvalidFilePathError,
    InvalidVersionIdError,
    LifecycleLockLostError,
    PlatformManagedKeyError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    ServerNotStoppedError,
    ServerPartlyDeletedError,
    UnreadableArchiveError,
    UploadBusyError,
)
from mc_server_dashboard_api.servers.domain.file_store import (
    FileEntry,
    FileEntryKind,
    VersionOrigin,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServerCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerName,
    ServerType,
    WorkerId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    ServerId as ServerScopeId,
)
from mc_server_dashboard_api.storage.adapters import fs as fs_adapter
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import RelPath
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import enter_client
from tests.community.fakes import FakeAuthzUnitOfWork
from tests.identity.fakes import FakeClock, make_user
from tests.identity.fakes import FakeUnitOfWork as IdentityFakeUnitOfWork
from tests.servers import archive_cap_shapes
from tests.servers.fakes import FakeControlPlane, FakeFileStore, FakeUnitOfWork
from tests.servers.streamed_upload import multipart_from, traced_peak
from tests.servers.test_files import _UNREADABLE_ARCHIVES
from tests.servers.upload_filenames import (
    accepted_filenames,
    post_raw_upload,
    refused_filenames,
)
from tests.storage.conftest import build_harness
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.faulty_s3 import Faults, faulty_s3_factory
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


class _SetChecker(PermissionChecker):
    """Grants only the listed permission codes (per-permission gate tests)."""

    def __init__(self, *, allowed: set[str]) -> None:
        self._allowed = allowed

    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return operation.value in self._allowed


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


class _FakeUpload:
    """Fake :class:`UploadFile`, carrying its exact call signature."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.calls: list[dict[str, object]] = []

    async def __call__(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        dir_path: str,
        filename: str,
        content: BinaryIO,
        extract: bool,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        self.calls.append(
            {
                "community_id": community_id,
                "server_id": server_id,
                "dir_path": dir_path,
                "filename": filename,
                # The request's spool, closed once the request ends.
                "content": content.read(),
                "extract": extract,
            }
        )
        if self._error is not None:
            raise self._error


class _FakeDownload:
    """Fake :class:`DownloadFile` with its file/dir method surface.

    The four methods mirror the real class's signatures exactly, down to the ids this
    double never reads; ``_app``'s ``download`` parameter names this class, so a
    shapeless stand-in cannot be substituted for it.
    """

    def __init__(
        self,
        *,
        is_dir: bool = False,
        file_content: bytes = b"",
        zip_chunks: list[bytes] | None = None,
        error: Exception | None = None,
        stream_error: Exception | None = None,
    ) -> None:
        self._is_dir = is_dir
        self._file_content = file_content
        self._zip_chunks = zip_chunks or [b"zip"]
        self._error = error
        # Raised on the download stream's FIRST iteration, where the real streams
        # locate what they read — after the probe has already answered.
        self._stream_error = stream_error
        self.calls: list[str] = []
        # Set once a begun download stream has been closed.
        self.stream_closed = False

    async def is_dir(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        rel_path: str,
    ) -> bool:
        self.calls.append("is_dir")
        if self._error is not None:
            raise self._error
        return self._is_dir

    async def file_stream(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        rel_path: str,
    ) -> AsyncIterator[bytes]:
        self.calls.append("file_stream")
        content = self._file_content

        async def _gen() -> AsyncIterator[bytes]:
            if self._stream_error is not None:
                raise self._stream_error
            # Yield in two chunks (when non-empty) so the route's StreamingResponse is
            # exercised as a real stream, not a single buffered blob.
            half = len(content) // 2
            try:
                if half:
                    yield content[:half]
                    yield content[half:]
                elif content:
                    yield content
            finally:
                self.stream_closed = True

        return _gen()

    async def file_size(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        rel_path: str,
    ) -> int | None:
        self.calls.append("file_size")
        return len(self._file_content)

    async def dir_zip(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        rel_path: str,
    ) -> AsyncIterator[bytes]:
        self.calls.append("dir_zip")

        async def _gen() -> AsyncIterator[bytes]:
            if self._stream_error is not None:
                raise self._stream_error
            try:
                for chunk in self._zip_chunks:
                    yield chunk
            finally:
                self.stream_closed = True

        return _gen()


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


# Set by _app so the download tests can mint real access tokens and grants against
# the same signing key and clock the app under test verifies with.
_clock: FakeClock
_tokens: JwtTokenService
_user: User


def _app(
    *,
    member: bool,
    allow: bool,
    permissions: set[str] | None = None,
    subject: User | None = None,
    read: _FakeUseCase | None = None,
    list_: _FakeUseCase | None = None,
    write: _FakeUseCase | None = None,
    history: _FakeUseCase | None = None,
    version: _FakeUseCase | None = None,
    rollback: _FakeUseCase | None = None,
    upload: _FakeUpload | None = None,
    download: _FakeDownload | None = None,
    rename: _FakeUseCase | None = None,
    delete: _FakeUseCase | None = None,
    mkdir: _FakeUseCase | None = None,
    search: _FakeUseCase | None = None,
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
    identity_uow = IdentityFakeUnitOfWork()
    identity_uow.users.seed(_user)
    app.dependency_overrides[get_current_user] = lambda: _user
    # The file download resolves its subject itself (Bearer *or* grant), so it goes
    # through these two use cases rather than get_current_user.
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
    if permissions is not None:
        app.dependency_overrides[get_permission_checker] = lambda: _SetChecker(
            allowed=permissions
        )
    else:
        app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(
            allow=allow
        )
    if read is not None:
        app.dependency_overrides[get_read_file] = lambda: read
    if list_ is not None:
        app.dependency_overrides[get_list_dir] = lambda: list_
    if write is not None:
        app.dependency_overrides[get_write_file] = lambda: write
    if history is not None:
        app.dependency_overrides[get_list_file_versions] = lambda: history
    if version is not None:
        app.dependency_overrides[get_read_file_version] = lambda: version
    if rollback is not None:
        app.dependency_overrides[get_rollback_file] = lambda: rollback
    if upload is not None:
        app.dependency_overrides[get_upload_file] = lambda: upload
    if download is not None:
        app.dependency_overrides[get_download_file] = lambda: download
    if rename is not None:
        app.dependency_overrides[get_rename_file] = lambda: rename
    if delete is not None:
        app.dependency_overrides[get_delete_file] = lambda: delete
    if mkdir is not None:
        app.dependency_overrides[get_make_dir] = lambda: mkdir
    if search is not None:
        app.dependency_overrides[get_search_files] = lambda: search
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return app


def _url(community: uuid.UUID, server: uuid.UUID, suffix: str = "") -> str:
    return f"/api/communities/{community}/servers/{server}/files{suffix}"


def _bearer() -> dict[str, str]:
    return {"Authorization": f"Bearer {_tokens.issue_access_token(_user.id)}"}


def test_non_member_gets_404_on_read() -> None:
    app = _app(member=False, allow=True, read=_FakeUseCase(result=b""))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_write() -> None:
    app = _app(member=True, allow=False, write=_FakeUseCase())
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "f"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 403


def test_read_returns_base64_content() -> None:
    raw = bytes(range(256))  # non-UTF-8 bytes prove no encoding mangling
    app = _app(member=True, allow=True, read=_FakeUseCase(result=raw))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "level.dat"})
    assert resp.status_code == 200
    body = resp.json()
    assert base64.b64decode(body["content_base64"]) == raw
    assert body["path"] == "level.dat"


def test_list_returns_entries() -> None:
    use_case = _FakeUseCase(
        result=DirListing(
            entries=[FileEntry(name="world", kind=FileEntryKind.DIRECTORY, size=0)]
        )
    )
    app = _app(member=True, allow=True, list_=use_case)
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4()), params={"path": ".", "list": "true"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["entries"] == [{"name": "world", "kind": "directory", "size": 0}]
    assert body["truncated"] is False


def test_list_surfaces_truncated_flag() -> None:
    use_case = _FakeUseCase(
        result=DirListing(
            entries=[FileEntry(name="world", kind=FileEntryKind.DIRECTORY, size=0)],
            truncated=True,
        )
    )
    app = _app(member=True, allow=True, list_=use_case)
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4()), params={"path": ".", "list": "true"}
    )
    assert resp.status_code == 200
    assert resp.json()["truncated"] is True


async def test_a_listed_name_that_is_not_utf8_is_shown_escaped(
    tmp_path: Path,
) -> None:
    # A name is bytes, and one that is not UTF-8 has no JSON encoding, so the listing
    # shows it as an object key holds it, not a 500. Through the real route, ListDir and
    # fs Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    await file_store.write_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="a\udcffb.dat",
        content=b"x",
    )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_list_dir] = lambda: ListDir(
        uow=uow, control_plane=FakeControlPlane(), file_store=file_store
    )

    resp = _client(app).get(
        _url(community, server), params={"path": ".", "list": "true"}
    )

    assert resp.status_code == 200
    assert resp.json()["entries"] == [
        {"name": "a\x7fffb.dat", "kind": "file", "size": 1}
    ]


def test_list_disconnected_worker_is_503() -> None:
    app = _app(
        member=True, allow=True, list_=_FakeUseCase(error=WorkerUnavailableError("x"))
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4()), params={"path": ".", "list": "true"}
    )
    assert resp.status_code == 503
    assert resp.json()["reason"] == "worker_unavailable"


def test_list_transitional_server_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        list_=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4()), params={"path": ".", "list": "true"}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_write_server_busy_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=ServerBusyError("s")),
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "level.dat"},
        json={"content_base64": "dGVzdA=="},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_busy"


def test_write_decodes_base64_and_passes_bytes() -> None:
    raw = bytes(range(256))
    use_case = _FakeUseCase()
    app = _app(member=True, allow=True, write=use_case)
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "level.dat"},
        json={"content_base64": base64.b64encode(raw).decode("ascii")},
    )
    assert resp.status_code == 204
    assert use_case.calls[0]["content"] == raw


def test_write_invalid_base64_is_422() -> None:
    app = _app(member=True, allow=True, write=_FakeUseCase())
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "f"},
        json={"content_base64": "not!base64!"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_base64"


def test_read_missing_file_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(error=ServerFileNotFoundError("x")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 404


def test_read_missing_server_is_404() -> None:
    app = _app(
        member=True, allow=True, read=_FakeUseCase(error=ServerNotFoundError("x"))
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 404


def test_read_traversal_is_422() -> None:
    app = _app(
        member=True, allow=True, read=_FakeUseCase(error=InvalidFilePathError("x"))
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "../escape"})
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


def test_read_is_a_directory_surfaces_reason() -> None:
    # A running-server read of a directory: the refined reason rides through to the 422
    # body rather than the misleading invalid_path.
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(error=InvalidFilePathError("x", reason="is_a_directory")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "config"})
    assert resp.status_code == 422
    assert resp.json()["reason"] == "is_a_directory"


def test_read_symlink_refused_surfaces_reason() -> None:
    # The reason both branches produce for a path-component symlink: the Worker for a
    # running server, Storage for one at rest. It must ride through to the 422 body,
    # because that reason is what selects the browser's "Symbolic links are not
    # allowed." sentence.
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(error=InvalidFilePathError("x", reason="symlink_refused")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4()), params={"path": "alias/inner.txt"}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "symlink_refused"


def test_read_payload_too_large_is_413() -> None:
    # A running-server read past the control-plane cap -> 413.
    app = _app(member=True, allow=True, read=_FakeUseCase(error=FileTooLargeError("x")))
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "big.bin"})
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"


# Far less than the file the reads below are refused: what the request may hold
# when it reads none of the file.
_UNREAD_PEAK = 1024 * 1024


# Two writes on the fs backend, at most 8 fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(8 * 10 + 30)
@pytest.mark.parametrize("route", ["file", "version"])
@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_a_stopped_read_past_the_edit_cap_is_refused_before_it_is_read(
    backend: str, route: str, shared_app: FastAPI, tmp_path: Path
) -> None:
    # A stopped server's file and a retained version are capped at the 4 MiB a running
    # read is, with the running read's 413. The store's size refuses them, so the
    # request holds none of the file.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(
        storage=build_harness(backend, tmp_path).storage
    )
    cid, sid = ServerCommunityId(community), ServerScopeId(server)
    await file_store.write_file(
        community_id=cid,
        server_id=sid,
        rel_path="big.bin",
        content=b"x" * (MAX_EDIT_BYTES + 1),
    )
    query = "path=big.bin"
    if route == "version":
        await file_store.write_file(
            community_id=cid, server_id=sid, rel_path="big.bin", content=b"small"
        )
        [version] = await file_store.list_versions(
            community_id=cid, server_id=sid, rel_path="big.bin"
        )
        query += f"&version_id={version.version_id}"
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_read_file] = lambda: ReadFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=file_store
    )
    app.dependency_overrides[get_read_file_version] = lambda: ReadFileVersion(
        uow=uow, file_store=file_store
    )
    url = _url(community, server, "/version" if route == "version" else "")

    async with shared_app.router.lifespan_context(shared_app):
        # The app's first request builds what later ones reuse: an untraced one first,
        # so the peak is this request's own.
        await _request(app, "GET", url, iter(()), query="path=absent&version_id=1")
        result, peak = await traced_peak(
            _request(app, "GET", url, iter(()), query=query)
        )

    assert result.status == 413, result.body
    assert result.json() == _FILE_TOO_LARGE
    assert peak < _UNREAD_PEAK, peak


def test_list_not_a_directory_surfaces_reason() -> None:
    app = _app(
        member=True,
        allow=True,
        list_=_FakeUseCase(error=InvalidFilePathError("x", reason="not_a_directory")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "server.properties", "list": "true"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "not_a_directory"


def test_read_transitional_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        read=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_read_disconnected_worker_is_503() -> None:
    app = _app(
        member=True, allow=True, read=_FakeUseCase(error=WorkerUnavailableError("x"))
    )
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 503
    assert resp.json()["reason"] == "worker_unavailable"


_FILE_TOO_LARGE = {
    "type": "urn:mcsd:error:file_too_large",
    "title": "Content Too Large",
    "status": 413,
    "reason": "file_too_large",
}


@pytest.mark.parametrize("size", [MAX_EDIT_BYTES, MAX_EDIT_BYTES + 1])
def test_write_of_the_longest_base64_reaches_the_use_case(
    size: int, body_credential: dict[str, str]
) -> None:
    # A file at the edit cap encodes to exactly MAX_EDIT_BASE64_CHARS, and is
    # written. So does one a byte past the cap (base64 pads to a multiple of
    # four): the string bound cannot tell them apart, and the use case's byte
    # check -- the 413 pinned in test_files.py -- still refuses that one.
    content = b"\xff" * size
    encoded = base64.b64encode(content).decode("ascii")
    assert len(encoded) == MAX_EDIT_BASE64_CHARS
    write = _FakeUseCase()
    app = _app(member=True, allow=True, write=write)
    client = _client(app)

    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "f"},
        json={"content_base64": encoded},
        headers=body_credential,
    )

    assert resp.status_code == 204
    assert write.calls[0]["content"] == content


def test_write_of_a_longer_base64_is_413_undecoded(
    monkeypatch: pytest.MonkeyPatch, body_credential: dict[str, str]
) -> None:
    # One character past the bound: refused as the over-size edit it is, before the
    # string is decoded.
    def decode(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("an over-long content_base64 was decoded")

    monkeypatch.setattr(base64, "b64decode", decode)
    write = _FakeUseCase()
    app = _app(member=True, allow=True, write=write)
    client = _client(app)

    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "f"},
        json={"content_base64": "A" * (MAX_EDIT_BASE64_CHARS + 1)},
        headers=body_credential,
    )

    assert resp.status_code == 413
    assert resp.headers["content-type"] == "application/problem+json"
    assert resp.json() == _FILE_TOO_LARGE
    assert write.calls == []


def test_write_body_past_its_limit_is_413(body_credential: dict[str, str]) -> None:
    # Further past the cap the body itself is over the route's limit, and is
    # refused while it streams in (test_http_body_limit.py) -- the same answer.
    write = _FakeUseCase()
    app = _app(member=True, allow=True, write=write)
    client = _client(app)

    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "f"},
        json={"content_base64": "A" * MAX_WRITE_BODY_BYTES},
        headers=body_credential,
    )

    assert resp.status_code == 413
    assert resp.json() == _FILE_TOO_LARGE
    assert write.calls == []


def test_write_oversized_is_413() -> None:
    app = _app(
        member=True, allow=True, write=_FakeUseCase(error=FileTooLargeError("x"))
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "f"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"


def test_write_traversal_is_422() -> None:
    app = _app(
        member=True, allow=True, write=_FakeUseCase(error=InvalidFilePathError("x"))
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "../escape"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


def test_write_symlink_refused_surfaces_reason() -> None:
    # A running-server write onto a refused symlink -> 422 with the honest reason rather
    # than invalid_path.
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=InvalidFilePathError("x", reason="symlink_refused")),
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "link"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "symlink_refused"


def test_write_name_too_long_surfaces_reason() -> None:
    # An over-long destination name is a modelled 422, not a bare ENAMETOOLONG 500.
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=InvalidFilePathError("x", reason="name_too_long")),
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "x" * 300},
        json={"content_base64": ""},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "name_too_long"


def test_write_platform_managed_key_is_422_naming_the_key() -> None:
    # A hand edit of server.properties that moves a platform-owned key is refused and
    # the response says which key is off limits.
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=PlatformManagedKeyError("server-port")),
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "server.properties"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["reason"] == "platform_managed_key"
    assert body["key"] == "server-port"


def test_write_under_a_file_parent_is_409() -> None:
    # A non-directory blocking a needed parent is the never-clobber 409.
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=FileAlreadyExistsError("file/child")),
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "file/child"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"


# 14 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(14 * 10 + 30)
async def test_a_write_lists_its_user_operation_and_size_in_the_history(
    tmp_path: Path,
) -> None:
    # A version records who changed the file away from it, and how. Through the real PUT
    # and history routes, WriteFile, ListFileVersions, the identity-backed directory and
    # fs Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    await file_store.write_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="f.txt",
        content=b"before",
    )
    alice = make_user(username="alice", email="alice@example.com")
    identity = IdentityFakeUnitOfWork()
    identity.users.seed(alice)
    app = cast(FastAPI, _app(member=True, allow=True, subject=alice))
    app.dependency_overrides[get_write_file] = lambda: WriteFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=file_store
    )
    app.dependency_overrides[get_list_file_versions] = lambda: ListFileVersions(
        uow=uow, file_store=file_store, users=IdentityAuthorDirectory(identity)
    )
    client = _client(app)

    written = client.put(
        _url(community, server),
        params={"path": "f.txt"},
        json={"content_base64": base64.b64encode(b"after").decode()},
    )
    resp = client.get(_url(community, server, "/history"), params={"path": "f.txt"})

    assert written.status_code == 204
    assert resp.status_code == 200
    [entry] = resp.json()["versions"]
    assert {key: value for key, value in entry.items() if key != "version_id"} == {
        "size": len(b"before"),
        "changed_by": str(alice.id.value),
        "changed_by_username": "alice",
        "operation": ops.FILE_WRITE,
    }


# 8 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(8 * 10 + 30)
async def test_a_running_edit_the_worker_refuses_leaves_no_user_on_the_version(
    tmp_path: Path,
) -> None:
    # A running edit retains the authoritative copy before the Worker edits the live
    # set. Its user belongs on that version only once the Worker accepts the edit: the
    # next edit's retain dedups against the version and records nothing, so a refused
    # user's name would stay on it.
    community, server = uuid.uuid4(), uuid.uuid4()
    row = _stopped_server(community, server)
    row.desired_state = DesiredState.RUNNING
    row.observed_state = ObservedState.RUNNING
    row.assigned_worker_id = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(row)
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    await file_store.write_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="f.txt",
        content=b"before",
    )
    erin = make_user(username="erin", email="erin@example.com")
    frank = make_user(username="frank", email="frank@example.com")
    identity = IdentityFakeUnitOfWork()
    identity.users.seed(erin)
    identity.users.seed(frank)
    app = cast(FastAPI, _app(member=True, allow=True, subject=erin))
    refused = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.FILE_ACCESS_DENIED)
    )
    app.dependency_overrides[get_write_file] = lambda: WriteFile(
        uow=uow, control_plane=refused, file_store=file_store
    )
    app.dependency_overrides[get_list_file_versions] = lambda: ListFileVersions(
        uow=uow, file_store=file_store, users=IdentityAuthorDirectory(identity)
    )
    client = _client(app)

    def edit() -> httpx2.Response:
        return client.put(
            _url(community, server),
            params={"path": "f.txt"},
            json={"content_base64": base64.b64encode(b"after").decode()},
        )

    by_erin = edit()
    app.dependency_overrides[get_current_user] = lambda: frank
    app.dependency_overrides[get_write_file] = lambda: WriteFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=file_store
    )
    by_frank = edit()
    resp = client.get(_url(community, server, "/history"), params={"path": "f.txt"})

    assert by_erin.status_code == 422
    assert by_frank.status_code == 204
    [entry] = resp.json()["versions"]
    assert {key: value for key, value in entry.items() if key != "version_id"} == {
        "size": len(b"before"),
        "changed_by": None,
        "changed_by_username": None,
        "operation": None,
    }


# 8 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(8 * 10 + 30)
@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_an_accepted_running_edit_at_retention_0_leaves_no_sidecar(
    backend: str, tmp_path: Path
) -> None:
    # At retention 0 the retain's own prune removes the version it captured, so the
    # accepted edit's user has no version to go beside: it is not recorded, rather than
    # left in a sidecar nothing lists or prunes.
    community, server = uuid.uuid4(), uuid.uuid4()
    row = _stopped_server(community, server)
    row.desired_state = DesiredState.RUNNING
    row.observed_state = ObservedState.RUNNING
    row.assigned_worker_id = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(row)
    harness = build_harness(backend, tmp_path, version_retention=0)
    file_store = StorageFileStoreAdapter(storage=harness.storage)
    await file_store.write_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="f.txt",
        content=b"before",
    )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_write_file] = lambda: WriteFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=file_store
    )

    resp = _client(app).put(
        _url(community, server),
        params={"path": "f.txt"},
        json={"content_base64": base64.b64encode(b"after").decode()},
    )

    assert resp.status_code == 204
    sidecars = harness.version_sidecars(
        StorageCommunityId(community), StorageServerId(server), RelPath("f.txt")
    )
    assert sidecars == {}


class _OriginOutageFileStore(FakeFileStore):
    async def record_origin(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        rel_path: str,
        version_id: str,
        origin: VersionOrigin,
    ) -> None:
        raise ServerFileStorageUnavailableError(str(server_id.value))


def test_a_running_edit_whose_user_is_not_recorded_is_audited_as_made() -> None:
    # The Worker applied the edit, then recording its user hit a store outage. The edit
    # stands, so it is audited as the success path does; the 503 tells the caller the
    # store is failing.
    community, server = uuid.uuid4(), uuid.uuid4()
    row = _stopped_server(community, server)
    row.desired_state = DesiredState.RUNNING
    row.observed_state = ObservedState.RUNNING
    row.assigned_worker_id = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(row)
    store = _OriginOutageFileStore()
    store.files["f.txt"] = b"old"
    recorder = RecordingAuditRecorder()
    app = cast(FastAPI, _app(member=True, allow=True, recorder=recorder))
    app.dependency_overrides[get_write_file] = lambda: WriteFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=store
    )

    resp = _client(app).put(
        _url(community, server),
        params={"path": "f.txt"},
        json={"content_base64": base64.b64encode(b"new").decode()},
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.FILE_WRITE, Outcome.SUCCESS)
    ]


@pytest.mark.parametrize(
    "door", ["upload", "upload-extract", "delete", "rollback", "running-write"]
)
def test_a_files_change_passes_its_user_and_operation_to_the_store(
    door: str,
) -> None:
    # Each Files change records its user and operation with the version it captures. A
    # write to a running server records them on the authoritative copy it retains.
    # Through the real routes and use cases.
    community, server = uuid.uuid4(), uuid.uuid4()
    row = _stopped_server(community, server)
    if door == "running-write":
        row.desired_state = DesiredState.RUNNING
        row.observed_state = ObservedState.RUNNING
        row.assigned_worker_id = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(row)
    store = FakeFileStore()
    store.files["f.txt"] = b"old"
    user = make_user()
    app = cast(FastAPI, _app(member=True, allow=True, subject=user))
    app.dependency_overrides[get_upload_file] = lambda: UploadFile(
        uow=uow, file_store=store
    )
    app.dependency_overrides[get_delete_file] = lambda: DeleteFile(
        uow=uow, file_store=store
    )
    app.dependency_overrides[get_rollback_file] = lambda: RollbackFile(
        uow=uow, file_store=store
    )
    app.dependency_overrides[get_write_file] = lambda: WriteFile(
        uow=uow, control_plane=FakeControlPlane(), file_store=store
    )
    client = _client(app)
    url = _url(community, server)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("f.txt", b"new")
    sends: dict[str, tuple[Callable[[], httpx2.Response], str]] = {
        "upload": (
            lambda: client.post(
                f"{url}/upload",
                params={"path": "."},
                files={"file": ("f.txt", b"new", "text/plain")},
            ),
            ops.FILE_UPLOAD,
        ),
        "upload-extract": (
            lambda: client.post(
                f"{url}/upload",
                params={"path": ".", "extract": "true"},
                files={"file": ("f.zip", archive.getvalue(), "application/zip")},
            ),
            ops.FILE_UPLOAD,
        ),
        "delete": (
            lambda: client.delete(url, params={"path": "f.txt"}),
            ops.FILE_DELETE,
        ),
        "rollback": (
            lambda: client.post(
                f"{url}/rollback",
                params={"path": "f.txt"},
                json={"version_id": "00000000000000000001-deadbeef"},
            ),
            ops.FILE_ROLLBACK,
        ),
        "running-write": (
            lambda: client.put(
                url,
                params={"path": "f.txt"},
                json={"content_base64": base64.b64encode(b"new").decode()},
            ),
            ops.FILE_WRITE,
        ),
    }
    send, operation = sends[door]

    assert send().status_code == 204
    assert store.origins == [VersionOrigin(actor_id=user.id.value, operation=operation)]


# 28 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(28 * 10 + 30)
async def test_a_history_entry_with_no_known_origin_or_user_lists_nulls(
    tmp_path: Path,
) -> None:
    # A version with no origin lists null for all three fields, and one whose user is
    # gone lists the id with a null username. An operation this API never records, a
    # lone surrogate here, lists as no origin, so stored text cannot break the response
    # or reach the drawer. Through the real history route, ListFileVersions and fs
    # Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    gone = uuid.uuid4()
    for content, origin in (
        (b"a", None),
        (b"bb", None),
        (b"ccc", VersionOrigin(actor_id=gone, operation=ops.FILE_WRITE)),
        (b"dddd", VersionOrigin(actor_id=gone, operation="\ud800")),
    ):
        await file_store.write_file(
            community_id=ServerCommunityId(community),
            server_id=ServerScopeId(server),
            rel_path="f.txt",
            content=content,
            origin=origin,
        )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_list_file_versions] = lambda: ListFileVersions(
        uow=uow,
        file_store=file_store,
        users=IdentityAuthorDirectory(IdentityFakeUnitOfWork()),
    )

    resp = _client(app).get(
        _url(community, server, "/history"), params={"path": "f.txt"}
    )

    assert resp.status_code == 200
    not_recorded = {
        "changed_by": None,
        "changed_by_username": None,
        "operation": None,
    }
    assert [
        {key: value for key, value in entry.items() if key != "version_id"}
        for entry in resp.json()["versions"]
    ] == [
        {"size": 3, **not_recorded},
        {
            "size": 2,
            "changed_by": str(gone),
            "changed_by_username": None,
            "operation": ops.FILE_WRITE,
        },
        {"size": 1, **not_recorded},
    ]


def test_version_returns_base64_content() -> None:
    raw = bytes(range(256))  # non-UTF-8 bytes prove no encoding mangling
    app = _app(member=True, allow=True, version=_FakeUseCase(result=raw))
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/version"),
        params={"path": "f", "version_id": "v1"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert base64.b64decode(body["content_base64"]) == raw
    assert body["path"] == "f"


def test_version_passes_path_and_version_id() -> None:
    use_case = _FakeUseCase(result=b"old")
    app = _app(member=True, allow=True, version=use_case)
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/version"),
        params={"path": "server.properties", "version_id": "v2"},
    )
    assert resp.status_code == 200
    assert use_case.calls[0]["rel_path"] == "server.properties"
    assert use_case.calls[0]["version_id"] == "v2"


def test_version_allowed_with_file_read() -> None:
    # The preview returns file content, so file:read (not file:history) gates it.
    app = _app(
        member=True,
        allow=False,
        permissions={"file:read"},
        version=_FakeUseCase(result=b"old"),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/version"),
        params={"path": "f", "version_id": "v1"},
    )
    assert resp.status_code == 200


def test_version_forbidden_with_file_history_only() -> None:
    # file:history lists versions but does not grant content access; reading a
    # historical version's bytes still requires file:read (else 403).
    app = _app(
        member=True,
        allow=False,
        permissions={"file:history"},
        version=_FakeUseCase(result=b"old"),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/version"),
        params={"path": "f", "version_id": "v1"},
    )
    assert resp.status_code == 403


def test_version_unknown_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        version=_FakeUseCase(error=ServerFileNotFoundError("x")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/version"),
        params={"path": "f", "version_id": "missing"},
    )
    assert resp.status_code == 404


def test_version_traversal_is_422() -> None:
    app = _app(
        member=True, allow=True, version=_FakeUseCase(error=InvalidFilePathError("x"))
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/version"),
        params={"path": "../escape", "version_id": "v1"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


def test_version_malformed_version_id_is_422() -> None:
    # A version_id outside the retained-version charset is bad client input, not an
    # internal fault: 422 invalid_version_id, never a 500.
    app = _app(
        member=True,
        allow=True,
        version=_FakeUseCase(error=InvalidVersionIdError("bad.id")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/version"),
        params={"path": "f", "version_id": "bad.id"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_version_id"


def test_rollback_success_is_204() -> None:
    use_case = _FakeUseCase()
    app = _app(member=True, allow=True, rollback=use_case)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": "f"},
        json={"version_id": "v1"},
    )
    assert resp.status_code == 204
    assert use_case.calls[0]["version_id"] == "v1"


def test_rollback_while_running_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        rollback=_FakeUseCase(error=ServerNotStoppedError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": "f"},
        json={"version_id": "v1"},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_not_stopped"


def test_rollback_malformed_version_id_is_422() -> None:
    # Same posture as the preview route: a malformed version_id is 422
    # invalid_version_id, never a 500.
    app = _app(
        member=True,
        allow=True,
        rollback=_FakeUseCase(error=InvalidVersionIdError("bad.id")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": "f"},
        json={"version_id": "bad.id"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_version_id"


def test_rollback_forwards_the_path_refusal_reason() -> None:
    # A rollback to a reserved root path answers the reason the other doors give, not a
    # blanket invalid_path.
    app = _app(
        member=True,
        allow=True,
        rollback=_FakeUseCase(
            error=InvalidFilePathError(".mcsd_generation", reason="reserved_name")
        ),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": ".mcsd_generation"},
        json={"version_id": "v1"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "reserved_name"


# 19 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(19 * 10 + 30)
@pytest.mark.parametrize("backend", ["fs", "object"])
async def test_a_rollback_below_a_file_is_409_destination_exists(
    backend: str, tmp_path: Path
) -> None:
    # A rollback writes the version back at its path. Once ``a`` is a file, that path
    # needs ``a`` as a directory, so the rollback is refused on either backend. Through
    # the real route, RollbackFile and Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(
        storage=FsStorage(tmp_path)
        if backend == "fs"
        else ObjectStorage(fake_s3_factory(FakeS3Store()))
    )
    community_id, server_id = ServerCommunityId(community), ServerScopeId(server)
    await file_store.write_file(
        community_id=community_id,
        server_id=server_id,
        rel_path="a/b.txt",
        content=b"v1",
    )
    await file_store.write_file(
        community_id=community_id,
        server_id=server_id,
        rel_path="a/b.txt",
        content=b"v2",
    )
    [version] = await file_store.list_versions(
        community_id=community_id, server_id=server_id, rel_path="a/b.txt"
    )
    await file_store.delete_dir(
        community_id=community_id, server_id=server_id, rel_path="a"
    )
    await file_store.write_file(
        community_id=community_id, server_id=server_id, rel_path="a", content=b"file"
    )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_rollback_file] = lambda: RollbackFile(
        uow=uow, file_store=file_store
    )

    resp = _client(app).post(
        _url(community, server, "/rollback"),
        params={"path": "a/b.txt"},
        json={"version_id": version.version_id},
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert (
        await file_store.read_file(
            community_id=community_id, server_id=server_id, rel_path="a"
        )
        == b"file"
    )
    root = await file_store.list_dir(
        community_id=community_id, server_id=server_id, rel_path="."
    )
    assert [(e.name, e.kind) for e in root] == [("a", FileEntryKind.FILE)]


# 12 fsyncs, at 10 s each plus 30 s.
@pytest.mark.timeout(12 * 10 + 30)
@pytest.mark.parametrize(
    ("door", "path", "version_id", "status", "body"),
    [
        ("history", "n" * 300, None, 200, {"path": "n" * 300, "versions": []}),
        ("version", "n" * 300, "00000000000000000000-deadbeef", 404, None),
        ("version", "f.txt", "v" * 300, 404, None),
        ("rollback", "f.txt", "v" * 300, 404, None),
    ],
)
async def test_an_over_long_name_at_a_version_door_is_a_miss_on_fs(
    door: str,
    path: str,
    version_id: str | None,
    status: int,
    body: dict[str, object] | None,
    tmp_path: Path,
) -> None:
    # Once a file is edited, fs holds a version ring, and a 300-byte path component or
    # version_id asked of it raises ENAMETOOLONG. Such a name holds nothing, so each
    # door answers what it answers for a path or version that is not there, as a read of
    # an over-long name does. Through the real routes, the use cases and Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    for content in (b"v1", b"v2"):
        await file_store.write_file(
            community_id=ServerCommunityId(community),
            server_id=ServerScopeId(server),
            rel_path="f.txt",
            content=content,
        )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_list_file_versions] = lambda: ListFileVersions(
        uow=uow,
        file_store=file_store,
        users=IdentityAuthorDirectory(IdentityFakeUnitOfWork()),
    )
    app.dependency_overrides[get_read_file_version] = lambda: ReadFileVersion(
        uow=uow, file_store=file_store
    )
    app.dependency_overrides[get_rollback_file] = lambda: RollbackFile(
        uow=uow, file_store=file_store
    )
    client = _client(app)

    if door == "rollback":
        resp = client.post(
            _url(community, server, "/rollback"),
            params={"path": path},
            json={"version_id": version_id},
        )
    else:
        params = {"path": path}
        if version_id is not None:
            params["version_id"] = version_id
        resp = client.get(_url(community, server, f"/{door}"), params=params)

    assert resp.status_code == status
    if body is not None:
        assert resp.json() == body


def test_a_rollback_of_a_managed_jar_is_409_content_dir_protected() -> None:
    # The Plugin API alone manages a top-level jar in the content directory. A rollback
    # there would restore a removed plugin's jar with no row, or put old bytes behind a
    # live row's sha256. Through the real route and RollbackFile.
    community, server = uuid.uuid4(), uuid.uuid4()
    paper = _stopped_server(community, server)
    paper.server_type = ServerType.PAPER
    uow = FakeUnitOfWork()
    uow.servers.seed(paper)
    file_store = FakeFileStore()
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_rollback_file] = lambda: RollbackFile(
        uow=uow, file_store=file_store
    )

    resp = _client(app).post(
        _url(community, server, "/rollback"),
        params={"path": "plugins/Essentials.jar"},
        json={"version_id": "v1"},
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "content_dir_protected"
    assert "rollback" not in [op for _, op in file_store.events]


def test_upload_single_file_is_204() -> None:
    upload = _FakeUpload()
    app = _app(member=True, allow=True, upload=upload)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        params={"path": "plugins"},
        files={"file": ("mod.jar", b"jar-bytes", "application/java-archive")},
    )
    assert resp.status_code == 204
    assert upload.calls[0]["filename"] == "mod.jar"
    assert upload.calls[0]["content"] == b"jar-bytes"
    assert upload.calls[0]["dir_path"] == "plugins"
    assert upload.calls[0]["extract"] is False


def test_upload_extract_flag_passed() -> None:
    upload = _FakeUpload()
    app = _app(member=True, allow=True, upload=upload)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        params={"path": ".", "extract": "true"},
        files={"file": ("pack.zip", b"zip-bytes", "application/zip")},
    )
    assert resp.status_code == 204
    assert upload.calls[0]["extract"] is True


def test_upload_requires_file_edit_permission() -> None:
    app = _app(member=True, allow=False, upload=_FakeUpload())
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        files={"file": ("f", b"x", "application/octet-stream")},
    )
    assert resp.status_code == 403


def test_upload_traversal_filename_is_422() -> None:
    app = _app(
        member=True,
        allow=True,
        upload=_FakeUpload(error=InvalidFilePathError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        files={"file": ("f", b"x", "application/octet-stream")},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


def test_upload_running_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        upload=_FakeUpload(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        files={"file": ("f", b"x", "application/octet-stream")},
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_upload_over_cap_is_413() -> None:
    app = _app(
        member=True, allow=True, upload=_FakeUpload(error=FileTooLargeError("x"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        files={"file": ("f", b"x", "application/octet-stream")},
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"


@pytest.mark.parametrize(
    ("max_entries", "max_bytes", "extract", "reason"),
    [
        (2, 10_000, True, "archive_too_large"),
        (10, 1000, True, "archive_too_large"),
        (10, 100, False, "file_too_large"),
    ],
    ids=["too many entries", "too much unpacked", "a plain upload over its cap"],
)
def test_an_extract_past_an_archive_cap_has_its_own_413(
    max_entries: int, max_bytes: int, extract: bool, reason: str
) -> None:
    # The upload itself can be far under the file cap, so its reason would mislead.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    store = FakeFileStore()
    upload = UploadFile(
        uow=uow, file_store=store, max_bytes=max_bytes, max_entries=max_entries
    )
    app = _app(member=True, allow=True)
    cast(FastAPI, app).dependency_overrides[get_upload_file] = lambda: upload
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in ("a.txt", "b.txt", "c.txt"):
            zf.writestr(name, b"0" * 500)

    resp = _client(app).post(
        _url(community, server, "/upload"),
        params={"path": ".", "extract": str(extract).lower()},
        files={"file": ("pack.zip", body.getvalue(), "application/zip")},
    )

    assert resp.status_code == 413
    assert resp.json()["reason"] == reason
    assert store.writes == []


def test_upload_unreadable_archive_is_422_invalid_archive() -> None:
    app = _app(
        member=True,
        allow=True,
        upload=_FakeUpload(error=UnreadableArchiveError("pack.zip")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        params={"path": ".", "extract": "true"},
        files={"file": ("pack.zip", b"x", "application/zip")},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert "detail" not in resp.json()


def _on_a_full_disk() -> BinaryIO:
    # A real buffered file whose every write fails with ENOSPC, so its flush and
    # its close meet the full disk too.
    return open("/dev/full", "w+b")  # noqa: SIM115


def test_an_extract_that_fills_the_temporary_directory_is_507_and_writes_nothing(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    store = FakeFileStore()
    app = _app(member=True, allow=True)
    cast(FastAPI, app).dependency_overrides[get_upload_file] = lambda: UploadFile(
        uow=uow, file_store=store
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.txt", b"a")
    monkeypatch.setattr(tempfile, "TemporaryFile", _on_a_full_disk)
    caplog.set_level(logging.WARNING)

    resp = _client(app).post(
        _url(community, server, "/upload"),
        params={"path": ".", "extract": "true"},
        files={"file": ("pack.zip", archive.getvalue(), "application/zip")},
    )

    assert resp.status_code == 507
    assert resp.json()["reason"] == "insufficient_storage"
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "ENOSPC" in record.getMessage()
    assert tempfile.gettempdir() in record.getMessage()
    assert store.files == {}


@pytest.mark.parametrize(("filename", "content"), _UNREADABLE_ARCHIVES)
def test_upload_extract_of_an_unreadable_archive_is_422_and_writes_nothing(
    filename: str, content: bytes
) -> None:
    # The real UploadFile behind the route: the archive reader's own exception is a
    # verdict about the upload, not a 500 internal_error.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    store = FakeFileStore()
    upload = UploadFile(uow=uow, file_store=store)
    app = _app(member=True, allow=True)
    cast(FastAPI, app).dependency_overrides[get_upload_file] = lambda: upload
    client = _client(app)

    resp = client.post(
        _url(community, server, "/upload"),
        params={"path": ".", "extract": "true"},
        files={"file": (filename, content, "application/octet-stream")},
    )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert store.writes == []


@pytest.mark.parametrize(
    ("build", "detail"),
    [
        pytest.param(
            archive_cap_shapes.global_pax_records,
            "a member with more than 32 PAX records",
            id="headers-over-the-limits",
        ),
        pytest.param(
            lambda: archive_cap_shapes.extended_header_chain(
                tarfile.GNUTYPE_LONGNAME, after_a_member=False
            ),
            None,
            id="chain-of-extended-headers",
        ),
    ],
)
def test_upload_extract_of_headers_tarfile_cannot_hold_is_422_and_writes_nothing(
    build: Callable[[], bytes], detail: str | None
) -> None:
    # Headers over the walk's limits are named in the detail, as at the backup upload; a
    # chain of extended headers tarfile cannot read is a 422 too.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    store = FakeFileStore()
    upload = UploadFile(uow=uow, file_store=store)
    app = _app(member=True, allow=True)
    cast(FastAPI, app).dependency_overrides[get_upload_file] = lambda: upload
    client = _client(app)

    resp = client.post(
        _url(community, server, "/upload"),
        params={"path": ".", "extract": "true"},
        files={"file": ("pack.tar.gz", build(), "application/gzip")},
    )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert resp.json().get("detail") == detail
    assert store.writes == []


async def test_upload_extract_of_a_member_below_a_file_is_409_and_writes_nothing(
    tmp_path: Path,
) -> None:
    # fs refuses a write below a file only when it reaches that member, by when the
    # members before it are written, so the extract checks every target first. Through
    # the real route, UploadFile and fs Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    community_id, server_id = ServerCommunityId(community), ServerScopeId(server)
    await file_store.write_file(
        community_id=community_id, server_id=server_id, rel_path="a.txt", content=b"a"
    )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("first.txt", "a.txt/x"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_upload_file] = lambda: UploadFile(
        uow=uow, file_store=file_store
    )

    resp = _client(app).post(
        _url(community, server, "/upload"),
        params={"path": ".", "extract": "true"},
        files={"file": ("pack.tar.gz", buf.getvalue(), "application/gzip")},
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert not await file_store.path_exists(
        community_id=community_id, server_id=server_id, rel_path="first.txt"
    )


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize("extract", [False, True])
async def test_an_upload_below_a_file_is_409_destination_exists(
    backend: str, extract: bool, tmp_path: Path
) -> None:
    # An upload into a path that is a file needs that name as a directory, so it is
    # refused on either backend. Through the real route, UploadFile and Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(
        storage=FsStorage(tmp_path)
        if backend == "fs"
        else ObjectStorage(fake_s3_factory(FakeS3Store()))
    )
    community_id, server_id = ServerCommunityId(community), ServerScopeId(server)
    await file_store.write_file(
        community_id=community_id, server_id=server_id, rel_path="a.txt", content=b"a"
    )
    if extract:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            info = tarfile.TarInfo("x.txt")
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
        upload = ("pack.tar.gz", buf.getvalue(), "application/gzip")
    else:
        upload = ("x.txt", b"x", "text/plain")
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_upload_file] = lambda: UploadFile(
        uow=uow, file_store=file_store
    )

    resp = _client(app).post(
        _url(community, server, "/upload"),
        params={"path": "a.txt", "extract": str(extract).lower()},
        files={"file": upload},
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"
    assert (
        await file_store.read_file(
            community_id=community_id, server_id=server_id, rel_path="a.txt"
        )
        == b"a"
    )
    root = await file_store.list_dir(
        community_id=community_id, server_id=server_id, rel_path="."
    )
    assert [(e.name, e.kind) for e in root] == [("a.txt", FileEntryKind.FILE)]


def test_download_file_returns_bytes() -> None:
    raw = bytes(range(256))
    app = _app(
        member=True, allow=True, download=_FakeDownload(is_dir=False, file_content=raw)
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "level.dat"},
        headers=_bearer(),
    )
    assert resp.status_code == 200
    assert resp.content == raw
    # The single-file branch streams with a Content-Length from the cheap size lookup
    # when known.
    assert resp.headers["content-length"] == str(len(raw))
    cd = resp.headers["content-disposition"]
    assert cd.startswith("attachment; ")
    assert 'filename="level.dat"' in cd
    assert "filename*=UTF-8''level.dat" in cd
    # An ordinary download carries no body, and its response is left alone by the
    # early-answer policy.
    assert "connection" not in resp.headers


@pytest.mark.parametrize(
    "framing", [{"Content-Length": "1024"}, {"Transfer-Encoding": "chunked"}]
)
def test_download_of_a_request_carrying_a_body_is_refused(
    framing: dict[str, str],
) -> None:
    # No route reads a GET's body, but the streaming download would read and
    # drop it while it streams; it is refused before the route runs.
    raw = bytes(range(256))
    app = _app(
        member=True, allow=True, download=_FakeDownload(is_dir=False, file_content=raw)
    )
    client = _client(app)
    resp = client.request(
        "GET",
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "level.dat"},
        headers={**_bearer(), **framing},
        content=iter([b"x" * 1024]),
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "request_too_large"
    assert resp.headers["connection"] == "close"


def test_download_dir_returns_zip_stream() -> None:
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(is_dir=True, zip_chunks=[b"PK", b"zip-tail"]),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "world"},
        headers=_bearer(),
    )
    assert resp.status_code == 200
    assert resp.content == b"PKzip-tail"
    assert resp.headers["content-type"] == "application/zip"
    cd = resp.headers["content-disposition"]
    assert 'filename="world.zip"' in cd
    assert "filename*=UTF-8''world.zip" in cd


def test_download_requires_file_read_permission() -> None:
    app = _app(member=True, allow=False, download=_FakeDownload())
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "f"},
        headers=_bearer(),
    )
    assert resp.status_code == 403


def test_download_missing_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=ServerFileNotFoundError("x")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "f"},
        headers=_bearer(),
    )
    assert resp.status_code == 404


def test_download_running_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "f"},
        headers=_bearer(),
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_download_filename_with_quote_is_sanitized() -> None:
    # A file named evil".zip must not break out of the quoted-string and inject
    # extra Content-Disposition parameters; the quote is replaced in the ASCII
    # fallback and the real name is carried percent-encoded in filename*.
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=False))
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": 'evil".zip'},
        headers=_bearer(),
    )
    assert resp.status_code == 200
    cd = resp.headers["content-disposition"]
    # The fallback must be a clean quoted-string with no embedded quote, so the
    # crafted name cannot inject extra parameters.
    assert cd == "attachment; filename=\"evil_.zip\"; filename*=UTF-8''evil%22.zip"


def test_download_unicode_filename_does_not_500() -> None:
    # A legitimate Unicode name has no latin-1 form, which is how Starlette encodes the
    # header; it goes out as an ASCII fallback plus a UTF-8 filename*.
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=False))
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "ワールド.zip"},
        headers=_bearer(),
    )
    assert resp.status_code == 200
    cd = resp.headers["content-disposition"]
    assert 'filename="____.zip"' in cd  # 4 non-ASCII kana -> 4 underscores
    assert "filename*=UTF-8''" in cd
    assert "%E3%83" in cd  # UTF-8 percent-encoding of the kana


# The files extract shares one small validation pool with the other archive upload
# doors, so they admit only a few uploads at a time between them and refuse the rest at
# once, before the use case reads the archive.


def _with_admission(app: object, admission: ArchiveUploadAdmission) -> None:
    cast(FastAPI, app).dependency_overrides[get_archive_upload_admission] = lambda: (
        admission
    )


def _post_upload(client: TestClient, *, extract: bool) -> httpx2.Response:
    return client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        params={"path": ".", "extract": str(extract).lower()},
        files={"file": ("pack.zip", b"zip-bytes", "application/zip")},
    )


def test_extract_while_every_admission_slot_is_held_is_503_upload_busy() -> None:
    upload = _FakeUpload()
    admission = ArchiveUploadAdmission(limit=1)
    app = _app(member=True, allow=True, upload=upload)
    _with_admission(app, admission)

    with admission.slot():
        resp = _post_upload(_client(app), extract=True)

    assert resp.status_code == 503
    assert resp.json()["reason"] == "upload_busy"
    # Nothing knows when a slot frees, so no number is invented.
    assert "Retry-After" not in resp.headers
    assert upload.calls == []


def test_an_upload_without_extract_takes_no_slot() -> None:
    upload = _FakeUpload()
    admission = ArchiveUploadAdmission(limit=1)
    app = _app(member=True, allow=True, upload=upload)
    _with_admission(app, admission)

    with admission.slot():
        resp = _post_upload(_client(app), extract=False)

    assert resp.status_code == 204
    assert upload.calls[0]["content"] == b"zip-bytes"


class _SlotProbingUpload(_FakeUpload):
    """A fake upload that records whether its request still holds a slot."""

    def __init__(
        self, admission: ArchiveUploadAdmission, *, error: Exception | None = None
    ) -> None:
        super().__init__(error=error)
        self._admission = admission
        self.held_a_slot: list[bool] = []

    async def __call__(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        dir_path: str,
        filename: str,
        content: BinaryIO,
        extract: bool,
        actor_id: uuid.UUID | None = None,
    ) -> None:
        try:
            with self._admission.slot():
                self.held_a_slot.append(False)
        except UploadBusyError:
            self.held_a_slot.append(True)
        await super().__call__(
            community_id=community_id,
            server_id=server_id,
            dir_path=dir_path,
            filename=filename,
            content=content,
            extract=extract,
            actor_id=actor_id,
        )


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        pytest.param(None, 204, id="extracted"),
        pytest.param(UnreadableArchiveError("pack.zip"), 422, id="refused"),
    ],
)
def test_an_extract_holds_a_slot_until_it_ends(
    error: Exception | None, status_code: int
) -> None:
    admission = ArchiveUploadAdmission(limit=1)
    upload = _SlotProbingUpload(admission, error=error)
    app = _app(member=True, allow=True, upload=upload)
    _with_admission(app, admission)

    resp = _post_upload(_client(app), extract=True)

    assert resp.status_code == status_code
    assert upload.held_a_slot == [True]
    with admission.slot():  # free again
        pass


# The part's filename becomes a file name under ``path``, so the upload refuses
# one no file can carry, as the resource-pack upload does. The path rules of the
# use case still apply on top.


@pytest.mark.parametrize(("filename", "charset"), refused_filenames(".txt"))
def test_upload_refuses_an_unsafe_filename(
    filename: bytes, charset: str | None
) -> None:
    upload = _FakeUpload()
    app = _app(member=True, allow=True, upload=upload)
    resp = post_raw_upload(
        _client(app),
        _url(uuid.uuid4(), uuid.uuid4(), "/upload?path=."),
        filename,
        charset=charset,
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_filename"
    assert upload.calls == []


@pytest.mark.parametrize("filename", accepted_filenames(".txt"))
def test_upload_accepts_a_unicode_filename(filename: str) -> None:
    upload = _FakeUpload()
    app = _app(member=True, allow=True, upload=upload)
    resp = post_raw_upload(
        _client(app),
        _url(uuid.uuid4(), uuid.uuid4(), "/upload?path=."),
        f'"{filename}"'.encode(),
    )
    assert resp.status_code == 204
    assert [call["filename"] for call in upload.calls] == [filename]


def test_upload_refuses_the_filename_before_reading_the_body() -> None:
    # The use case is what reads the part.
    upload = _FakeUpload()
    app = _app(member=True, allow=True, upload=upload)
    resp = post_raw_upload(
        _client(app), _url(uuid.uuid4(), uuid.uuid4(), "/upload?path=."), b'"a\nb"'
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_filename"
    assert upload.calls == []


def test_extract_refuses_the_filename_before_taking_a_slot() -> None:
    # A name no retry can fix is refused as such, not as a busy server.
    upload = _FakeUpload()
    admission = ArchiveUploadAdmission(limit=1)
    app = _app(member=True, allow=True, upload=upload)
    _with_admission(app, admission)

    with admission.slot():
        resp = post_raw_upload(
            _client(app),
            _url(uuid.uuid4(), uuid.uuid4(), "/upload?path=.&extract=true"),
            b'"a\nb.zip"',
        )

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_filename"
    assert upload.calls == []


def test_write_success_records_file_write_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, write=_FakeUseCase(), recorder=recorder)
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "level.dat"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.FILE_WRITE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_FILE


def test_write_unsettled_records_denied_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "f"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.FILE_WRITE]
    assert recorder.events[0].outcome is Outcome.DENIED


@pytest.mark.parametrize(
    ("error", "status_code", "reason"),
    [
        (WorkerUnavailableError("x"), 503, "worker_unavailable"),
        (CommandDispatchError("x"), 409, "command_failed"),
    ],
)
def test_a_live_edit_the_worker_failed_or_never_answered_is_audited_as_an_error(
    error: Exception, status_code: int, reason: str
) -> None:
    # The Worker writes before it answers, so the edit may stand.
    user = make_user()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=error),
        recorder=recorder,
        subject=user,
    )
    resp = _client(app).put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "ops.json"},
        json={"content_base64": ""},
    )

    assert resp.status_code == status_code
    assert resp.json()["reason"] == reason
    [event] = recorder.events
    assert (event.operation, event.outcome) == (ops.FILE_WRITE, Outcome.ERROR)
    assert event.actor_id == user.id.value


@pytest.mark.parametrize(
    ("route", "operation"),
    [
        ("write", ops.FILE_WRITE),
        ("rollback", ops.FILE_ROLLBACK),
        ("upload", ops.FILE_UPLOAD),
        ("rename", ops.FILE_RENAME),
        ("delete", ops.FILE_DELETE),
        ("mkdir", ops.FILE_MKDIR),
    ],
)
def test_a_lost_lifecycle_lock_is_503_and_audited_as_an_error(
    route: str, operation: str
) -> None:
    # The lock was lost before the write it guards, as a busy lock is refused before it:
    # both are audited.
    recorder = RecordingAuditRecorder()
    error = LifecycleLockLostError("x")
    use_case: dict[str, Any] = {
        route: _FakeUpload(error=error)
        if route == "upload"
        else _FakeUseCase(error=error)
    }
    app = _app(member=True, allow=True, recorder=recorder, **use_case)
    client = _client(app)
    base = _url(uuid.uuid4(), uuid.uuid4())
    if route == "write":
        resp = client.put(base, params={"path": "f"}, json={"content_base64": ""})
    elif route == "rollback":
        resp = client.post(
            f"{base}/rollback", params={"path": "f"}, json={"version_id": "v1"}
        )
    elif route == "upload":
        resp = client.post(
            f"{base}/upload", files={"file": ("f", b"x", "application/octet-stream")}
        )
    elif route == "rename":
        resp = client.post(f"{base}/rename", json={"from": "a", "to": "b"})
    elif route == "delete":
        resp = client.delete(base, params={"path": "f"})
    else:
        resp = client.post(f"{base}/directories", params={"path": "p"})

    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.ERROR


@pytest.mark.parametrize(
    ("route", "operation"),
    [
        ("write", ops.FILE_WRITE),
        ("rollback", ops.FILE_ROLLBACK),
        ("upload", ops.FILE_UPLOAD),
        ("rename", ops.FILE_RENAME),
        ("delete", ops.FILE_DELETE),
        ("mkdir", ops.FILE_MKDIR),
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
    # At rest, but the stop still holds its Worker for the final snapshot, which would
    # publish over the write; or its delete got past its prune. Each is refused and
    # audited like an unsettled server, under its own reason.
    recorder = RecordingAuditRecorder()
    raised = error("x")
    use_case: dict[str, Any] = {
        route: _FakeUpload(error=raised)
        if route == "upload"
        else _FakeUseCase(error=raised)
    }
    app = _app(member=True, allow=True, recorder=recorder, **use_case)
    client = _client(app)
    base = _url(uuid.uuid4(), uuid.uuid4())
    if route == "write":
        resp = client.put(base, params={"path": "f"}, json={"content_base64": ""})
    elif route == "rollback":
        resp = client.post(
            f"{base}/rollback", params={"path": "f"}, json={"version_id": "v1"}
        )
    elif route == "upload":
        resp = client.post(
            f"{base}/upload", files={"file": ("f", b"x", "application/octet-stream")}
        )
    elif route == "rename":
        resp = client.post(f"{base}/rename", json={"from": "a", "to": "b"})
    elif route == "delete":
        resp = client.delete(base, params={"path": "f"})
    else:
        resp = client.post(f"{base}/directories", params={"path": "p"})

    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_write_validation_failure_is_not_audited() -> None:
    # A 422 (invalid path) is raised before the audit record: a validation reject is not
    # audited.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(error=InvalidFilePathError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "../escape"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 422
    assert recorder.events == []


def test_rollback_success_records_file_rollback_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, rollback=_FakeUseCase(), recorder=recorder)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": "f"},
        json={"version_id": "v1"},
    )
    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.FILE_ROLLBACK]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_FILE


def test_rollback_while_running_records_denied_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        rollback=_FakeUseCase(error=ServerNotStoppedError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": "f"},
        json={"version_id": "v1"},
    )
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.FILE_ROLLBACK]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_upload_success_records_file_upload_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, upload=_FakeUpload(), recorder=recorder)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        files={"file": ("mod.jar", b"jar", "application/octet-stream")},
    )
    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.FILE_UPLOAD]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_FILE


def test_upload_unsettled_records_denied_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        upload=_FakeUpload(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        files={"file": ("f", b"x", "application/octet-stream")},
    )
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.FILE_UPLOAD]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_download_success_records_file_download_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(is_dir=False, file_content=b"x"),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "f"},
        headers=_bearer(),
    )
    assert resp.status_code == 200
    assert [e.operation for e in recorder.events] == [ops.FILE_DOWNLOAD]
    assert recorder.events[0].outcome is Outcome.SUCCESS


def test_download_unsettled_records_denied_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "f"},
        headers=_bearer(),
    )
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.FILE_DOWNLOAD]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_download_validation_failure_is_not_audited() -> None:
    # A 422 (invalid path) is raised before the audit record: a validation reject is not
    # audited.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=InvalidFilePathError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "../escape"},
        headers=_bearer(),
    )
    assert resp.status_code == 422
    assert recorder.events == []


def test_rename_is_204_and_passes_paths() -> None:
    rename = _FakeUseCase()
    app = _app(member=True, allow=True, rename=rename)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "old.txt", "to": "new.txt"},
    )
    assert resp.status_code == 204
    assert rename.calls[0]["from_path"] == "old.txt"
    assert rename.calls[0]["to_path"] == "new.txt"


def test_rename_requires_file_edit_permission() -> None:
    app = _app(member=True, allow=False, rename=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "a", "to": "b"},
    )
    assert resp.status_code == 403


def test_rename_missing_source_is_404() -> None:
    app = _app(
        member=True, allow=True, rename=_FakeUseCase(error=ServerFileNotFoundError("x"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"), json={"from": "a", "to": "b"}
    )
    assert resp.status_code == 404


def test_rename_existing_destination_is_409() -> None:
    app = _app(
        member=True, allow=True, rename=_FakeUseCase(error=FileAlreadyExistsError("b"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"), json={"from": "a", "to": "b"}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"


def test_rename_traversal_is_422() -> None:
    app = _app(
        member=True, allow=True, rename=_FakeUseCase(error=InvalidFilePathError("x"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "a", "to": "../escape"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


def test_rename_to_over_long_destination_surfaces_name_too_long() -> None:
    # An over-long rename destination is a modelled 422 name_too_long, not a bare
    # ENAMETOOLONG 500 — the route forwards exc.reason.
    app = _app(
        member=True,
        allow=True,
        rename=_FakeUseCase(error=InvalidFilePathError("x", reason="name_too_long")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "a", "to": "x" * 300},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "name_too_long"


def test_rename_running_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        rename=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"), json={"from": "a", "to": "b"}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_rename_success_records_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, rename=_FakeUseCase(), recorder=recorder)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"), json={"from": "a", "to": "b"}
    )
    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.FILE_RENAME]
    assert recorder.events[0].outcome is Outcome.SUCCESS


def test_rename_unsettled_records_denied_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        rename=_FakeUseCase(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"), json={"from": "a", "to": "b"}
    )
    assert resp.status_code == 409
    assert [e.operation for e in recorder.events] == [ops.FILE_RENAME]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_delete_is_204_and_passes_path() -> None:
    delete = _FakeUseCase()
    app = _app(member=True, allow=True, delete=delete)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "old.txt"})
    assert resp.status_code == 204
    assert delete.calls[0]["rel_path"] == "old.txt"


def test_delete_requires_file_edit_permission() -> None:
    app = _app(member=True, allow=False, delete=_FakeUseCase())
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 403


def test_delete_missing_is_404() -> None:
    app = _app(
        member=True, allow=True, delete=_FakeUseCase(error=ServerFileNotFoundError("x"))
    )
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 404


def test_delete_running_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        delete=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_delete_success_records_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, delete=_FakeUseCase(), recorder=recorder)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4()), params={"path": "f"})
    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.FILE_DELETE]
    assert recorder.events[0].outcome is Outcome.SUCCESS


def test_mkdir_is_204_and_passes_path() -> None:
    mkdir = _FakeUseCase()
    app = _app(member=True, allow=True, mkdir=mkdir)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"), params={"path": "plugins"}
    )
    assert resp.status_code == 204
    assert mkdir.calls[0]["rel_path"] == "plugins"


def test_mkdir_requires_file_edit_permission() -> None:
    app = _app(member=True, allow=False, mkdir=_FakeUseCase())
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"), params={"path": "p"}
    )
    assert resp.status_code == 403


def test_mkdir_traversal_is_422() -> None:
    app = _app(
        member=True, allow=True, mkdir=_FakeUseCase(error=InvalidFilePathError("x"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"), params={"path": "../escape"}
    )
    assert resp.status_code == 422


def test_mkdir_over_long_name_surfaces_name_too_long() -> None:
    # An over-long directory name is a modelled 422 name_too_long, not a bare
    # ENAMETOOLONG 500 — the route forwards exc.reason.
    app = _app(
        member=True,
        allow=True,
        mkdir=_FakeUseCase(error=InvalidFilePathError("x", reason="name_too_long")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"), params={"path": "x" * 300}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "name_too_long"


def test_mkdir_onto_a_file_is_409() -> None:
    # make_dir onto a name held by a file (or an ancestor that is a file) is the
    # never-clobber 409, not a raw EEXIST/ENOTDIR 500.
    app = _app(
        member=True,
        allow=True,
        mkdir=_FakeUseCase(error=FileAlreadyExistsError("occupied")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"), params={"path": "occupied"}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "destination_exists"


def test_mkdir_running_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        mkdir=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"), params={"path": "p"}
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_mkdir_success_records_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, mkdir=_FakeUseCase(), recorder=recorder)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"), params={"path": "p"}
    )
    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.FILE_MKDIR]


@pytest.mark.parametrize("path", ["plugins/Foo.jar", "plugins/Foo.jar/sub"])
def test_a_mkdir_at_or_below_a_managed_jar_name_is_409_content_dir_protected(
    path: str,
) -> None:
    # A folder at a managed jar's name -- made directly, or as the missing parent of a
    # deeper one -- could then neither be deleted nor renamed, since both refuse that
    # name. Through the real route and MakeDir.
    community, server = uuid.uuid4(), uuid.uuid4()
    paper = _stopped_server(community, server)
    paper.server_type = ServerType.PAPER
    uow = FakeUnitOfWork()
    uow.servers.seed(paper)
    file_store = FakeFileStore()
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_make_dir] = lambda: MakeDir(
        uow=uow, file_store=file_store
    )

    resp = _client(app).post(
        _url(community, server, "/directories"), params={"path": path}
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "content_dir_protected"
    assert "make-dir" not in [op for _, op in file_store.events]


def test_search_returns_paths_and_the_limit_that_ended_it() -> None:
    result = SearchResult(paths=["config/ops.json"], stopped_by="files")
    search = _FakeUseCase(result=result)
    app = _app(member=True, allow=True, search=search)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/search"),
        json={"query": "ops", "by": "name", "max_results": 50},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["paths"] == ["config/ops.json"]
    assert (body["truncated"], body["stopped_by"]) == (True, "files")
    assert search.calls[0]["query"] == "ops"
    assert search.calls[0]["by"] == "name"
    assert search.calls[0]["max_results"] == 50


def test_search_requires_file_read_permission() -> None:
    app = _app(member=True, allow=False, search=_FakeUseCase())
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/search"), json={"query": "x"})
    assert resp.status_code == 403


def test_search_invalid_by_is_422() -> None:
    app = _app(
        member=True, allow=True, search=_FakeUseCase(error=InvalidFilePathError("x"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/search"),
        json={"query": "x", "by": "regex"},
    )
    assert resp.status_code == 422


def test_search_running_is_409() -> None:
    app = _app(
        member=True,
        allow=True,
        search=_FakeUseCase(error=ServerFilesUnsettledError("x")),
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/search"), json={"query": "x"})
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"


def test_search_success_records_audit() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        search=_FakeUseCase(result=SearchResult(paths=[], stopped_by=None)),
        recorder=recorder,
    )
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/search"), json={"query": "x"})
    assert resp.status_code == 200
    assert [e.operation for e in recorder.events] == [ops.FILE_SEARCH]
    assert recorder.events[0].outcome is Outcome.SUCCESS


async def test_a_search_ends_quietly_when_its_client_disconnects() -> None:
    # An exception out of the app is what the server logs as an ERROR.
    started = asyncio.Event()
    cancelled = False

    async def search(**_: object) -> SearchResult:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise
        raise AssertionError

    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_search_files] = lambda: search
    body = [b'{"query": "x"}']

    async def receive() -> Message:
        if body:
            return {"type": "http.request", "body": body.pop(), "more_body": False}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(_: Message) -> None:
        pass

    path = _url(uuid.uuid4(), uuid.uuid4(), "/search")
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    await asyncio.wait_for(app(scope, receive, send), 10)

    assert cancelled


def test_search_refuses_a_lone_surrogate_in_the_query() -> None:
    # A lone surrogate has no UTF-8 encoding, so the real use case, which encodes the
    # query, would fail on it.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_search_files] = lambda: SearchFiles(
        uow=uow, file_store=FakeFileStore()
    )
    resp = _client(app).post(
        _url(community, server, "/search"),
        content=json.dumps({"query": "a\ud800b", "by": "content"}),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["reason"] == "validation_error"
    assert [error["loc"] for error in body["errors"]] == [["body", "query"]]


async def test_a_found_name_that_is_not_utf8_is_shown_escaped(
    tmp_path: Path,
) -> None:
    # A name that is not UTF-8 has no JSON encoding; it is shown as the listing shows
    # it. Through the real route, SearchFiles and fs Storage.
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    await file_store.write_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="a\udcffb.dat",
        content=b"x",
    )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_search_files] = lambda: SearchFiles(
        uow=uow, file_store=file_store
    )

    resp = _client(app).post(
        _url(community, server, "/search"), json={"query": "a", "by": "name"}
    )

    assert resp.status_code == 200
    assert resp.json() == {
        "paths": ["a\x7fffb.dat"],
        "truncated": False,
        "stopped_by": None,
    }


def test_file_read_grant_on_one_server_opens_exactly_that_server() -> None:
    user_id = uuid.uuid4()
    community = uuid.uuid4()
    server_x = uuid.uuid4()
    server_y = uuid.uuid4()

    authz_uow = FakeAuthzUnitOfWork()
    user = UserId(user_id)
    com = CommunityId(community)
    # Member with no role permissions, but a per-resource file:read grant on X.
    authz_uow.add_role(user, com, set())
    authz_uow.add_grant(user, com, "server", server_x, {Permission("file:read")})

    app = _shared_app
    app.dependency_overrides.clear()
    user_obj = make_user()
    user_obj.id = type(user_obj.id)(user_id)
    app.dependency_overrides[get_current_user] = lambda: user_obj
    app.dependency_overrides[get_membership_visibility] = lambda: (
        RepositoryMembershipVisibility(authz_uow)
    )
    app.dependency_overrides[get_permission_checker] = lambda: (
        RoleGrantPermissionChecker(authz_uow)
    )
    app.dependency_overrides[get_read_file] = lambda: _FakeUseCase(result=b"ok")
    client = _client(app)

    opened = client.get(_url(community, server_x), params={"path": "f"})
    assert opened.status_code == 200

    blocked = client.get(_url(community, server_y), params={"path": "f"})
    assert blocked.status_code == 403


_NOW_SERVER = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


def _stopped_server(community: uuid.UUID, server: uuid.UUID) -> Server:
    return Server(
        id=ServerScopeId(server),
        community_id=ServerCommunityId(community),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=_NOW_SERVER,
        assigned_worker_id=None,
        created_at=_NOW_SERVER,
        updated_at=_NOW_SERVER,
    )


def _real_write_app(
    tmp_path: object, community: uuid.UUID, server: uuid.UUID
) -> object:
    """Wire the write route to a REAL WriteFile over real fs Storage.

    Drives the actual RelPath through the seam (rather than a faked use case), so a
    control-character path is rejected by RelPath and surfaces as a 422 at the edge
    exactly as a traversal path does.
    """

    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))  # type: ignore[arg-type]
    use_case = WriteFile(uow=uow, control_plane=None, file_store=file_store)  # type: ignore[arg-type]

    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: make_user()
    app.dependency_overrides[get_membership_visibility] = lambda: _FakeVisibility(
        member=True
    )
    app.dependency_overrides[get_permission_checker] = lambda: _FakeChecker(allow=True)
    app.dependency_overrides[get_write_file] = lambda: use_case
    return app


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        # The request rule refuses a NUL in any request string first.
        ("foo\x00bar", "validation_error"),
        ("config\r\nx", "invalid_path"),
        ("a\x1fb", "invalid_path"),
    ],
)
def test_write_control_char_path_is_422(
    tmp_path: object, bad: str, reason: str
) -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _real_write_app(tmp_path, community, server)
    client = _client(app)

    resp = client.put(
        _url(community, server),
        params={"path": bad},
        json={"content_base64": ""},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == reason


def test_write_unicode_path_is_accepted(tmp_path: object) -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _real_write_app(tmp_path, community, server)
    client = _client(app)

    resp = client.put(
        _url(community, server),
        params={"path": "世界/レベル.dat"},
        json={"content_base64": ""},
    )
    assert resp.status_code == 204


# A JSON encoder may write the ``/`` of the base64 alphabet as ``\/`` (PHP's does by
# default), which doubles that character on the wire. The body limit has to carry the
# file cap in that serialization too; the bound on the PARSED string is the same either
# way. These run through the real router, body limit and WriteFile, over real fs
# Storage.

# Every byte value, so the base64 uses its whole alphabet -- "/" included.
_MIXED_AT_CAP = bytes(range(256)) * (MAX_EDIT_BYTES // 256)
# All 0xFF encodes to nothing but "/" (and padding): the most escaping can add.
_ALL_SLASHES_AT_CAP = b"\xff" * MAX_EDIT_BYTES


def _edit_body(content: bytes, *, escape_slashes: bool) -> bytes:
    encoded = base64.b64encode(content).decode("ascii")
    if escape_slashes:
        encoded = encoded.replace("/", "\\/")
    # Spaced like json.dumps' default separators: insignificant whitespace.
    return ('{"content_base64": "' + encoded + '"}').encode("ascii")


def _put_raw(
    client: TestClient, url: str, body: bytes, credential: dict[str, str]
) -> httpx2.Response:
    return client.put(
        url,
        params={"path": "f.bin"},
        content=body,
        headers={"content-type": "application/json", **credential},
    )


def _stored(tmp_path: object) -> list[bytes]:
    return [p.read_bytes() for p in Path(str(tmp_path)).rglob("*") if p.is_file()]


@pytest.mark.parametrize("escape_slashes", [False, True], ids=["plain", "escaped"])
@pytest.mark.parametrize(
    "content", [_MIXED_AT_CAP, _ALL_SLASHES_AT_CAP], ids=["mixed", "all-slashes"]
)
def test_write_at_the_cap_is_stored_in_either_serialization(
    tmp_path: object,
    content: bytes,
    escape_slashes: bool,
    body_credential: dict[str, str],
) -> None:
    assert len(content) == MAX_EDIT_BYTES
    community, server = uuid.uuid4(), uuid.uuid4()
    client = _client(_real_write_app(tmp_path, community, server))
    body = _edit_body(content, escape_slashes=escape_slashes)
    assert len(body) <= MAX_WRITE_BODY_BYTES

    resp = _put_raw(client, _url(community, server), body, body_credential)

    assert resp.status_code == 204
    assert content in _stored(tmp_path)


def test_the_fully_escaped_cap_is_the_largest_supported_body() -> None:
    # The worst case the limit is derived from: every character escaped.
    body = _edit_body(_ALL_SLASHES_AT_CAP, escape_slashes=True)
    assert 2 * (MAX_EDIT_BASE64_CHARS - 2) < len(body) <= MAX_WRITE_BODY_BYTES


@pytest.mark.parametrize("escape_slashes", [False, True], ids=["plain", "escaped"])
def test_write_one_byte_past_the_cap_is_413_in_either_serialization(
    tmp_path: object, escape_slashes: bool, body_credential: dict[str, str]
) -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    client = _client(_real_write_app(tmp_path, community, server))
    body = _edit_body(_MIXED_AT_CAP + b"\x00", escape_slashes=escape_slashes)

    resp = _put_raw(client, _url(community, server), body, body_credential)

    assert resp.status_code == 413
    assert resp.json() == _FILE_TOO_LARGE
    assert _stored(tmp_path) == []


@pytest.mark.parametrize("past", [0, 1])
def test_write_body_limit_is_exact(
    tmp_path: object, past: int, body_credential: dict[str, str]
) -> None:
    # Padding the JSON with insignificant whitespace sizes the body without
    # changing the file in it: at exactly the limit it is read and stored, one
    # byte past it the body limit refuses it.
    community, server = uuid.uuid4(), uuid.uuid4()
    client = _client(_real_write_app(tmp_path, community, server))
    body = _edit_body(_MIXED_AT_CAP, escape_slashes=False)
    body = body + b" " * (MAX_WRITE_BODY_BYTES + past - len(body))

    resp = _put_raw(client, _url(community, server), body, body_credential)

    if past:
        assert resp.status_code == 413
        assert resp.json() == _FILE_TOO_LARGE
        assert _stored(tmp_path) == []
    else:
        assert resp.status_code == 204
        assert _MIXED_AT_CAP in _stored(tmp_path)


def _mint(
    client: TestClient, community: uuid.UUID, server: uuid.UUID, path: str
) -> httpx2.Response:
    return client.post(
        _url(community, server, "/download-grant"),
        params={"path": path},
        headers=_bearer(),
    )


def _file_grant_url(
    community: uuid.UUID, server: uuid.UUID, path: str, *, subject: User
) -> str:
    """The download URL a grant minted for this (server, path) would produce."""

    issued = _tokens.issue_download_grant(
        subject.id, file_download_grant_resource(community, server, path)
    )
    return (
        f"{_url(community, server, '/download')}"
        f"?path={quote(path, safe='')}&grant={issued.token}"
    )


def test_non_member_gets_404_on_file_download_grant() -> None:
    app = _app(member=False, allow=True, download=_FakeDownload())
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4(), "world").status_code == 404


def test_member_without_permission_gets_403_on_file_download_grant() -> None:
    app = _app(member=True, allow=False, download=_FakeDownload())
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4(), "world").status_code == 403


def test_file_download_grant_for_a_missing_path_is_404() -> None:
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=ServerFileNotFoundError("x")),
    )
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4(), "gone").status_code == 404


def test_file_download_grant_for_a_traversal_path_is_422() -> None:
    app = _app(
        member=True, allow=True, download=_FakeDownload(error=InvalidFilePathError("x"))
    )
    client = _client(app)
    resp = _mint(client, uuid.uuid4(), uuid.uuid4(), "../escape")
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


def test_file_download_grant_for_a_symlink_path_surfaces_the_symlink_reason() -> None:
    # The Web UI mints a grant BEFORE any download, so a symlink path is refused here
    # and the download is never reached. The mint must give the reason the read route
    # gives, or the browser would say "Invalid path" for a path the read answers
    # "Symbolic links are not allowed." for.
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(
            error=InvalidFilePathError("x", reason="symlink_refused")
        ),
    )
    client = _client(app)
    resp = _mint(client, uuid.uuid4(), uuid.uuid4(), "alias/inner.txt")
    assert resp.status_code == 422
    assert resp.json()["reason"] == "symlink_refused"


def test_download_of_a_symlink_path_surfaces_the_symlink_reason() -> None:
    # A grant minted before the link was planted, or a direct Bearer download, still has
    # to answer with the reason the read route gives rather than a blanket invalid_path.
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(
            error=InvalidFilePathError("x", reason="symlink_refused")
        ),
    )
    client = _client(app)
    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "alias/inner.txt"},
        headers=_bearer(),
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "symlink_refused"


def test_file_download_grant_for_a_running_server_is_409_and_audits_denied() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)
    resp = _mint(client, uuid.uuid4(), uuid.uuid4(), "world")
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_unsettled"
    # The denied row the download would have recorded: minting first must not
    # delete denied-download visibility from the audit log.
    assert [e.operation for e in recorder.events] == [ops.FILE_DOWNLOAD]
    assert recorder.events[0].outcome is Outcome.DENIED


def test_file_download_grant_response_is_not_cached_and_reports_expiry() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    resp = _mint(client, community, server, "world/nether")
    assert resp.status_code == 200
    # A URL that carries a credential must never sit in a shared cache.
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["download_url"].startswith(
        f"{_url(community, server, '/download')}?path=world%2Fnether&grant="
    )
    assert body["expires_at"] == (
        _NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS)
    ).isoformat().replace("+00:00", "Z")


def test_minting_a_file_grant_records_no_audit_event() -> None:
    # Bytes leave the system at redemption, not at issuance.
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True, allow=True, download=_FakeDownload(is_dir=True), recorder=recorder
    )
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4(), "world").status_code == 200
    assert recorder.events == []


def test_minted_file_url_downloads_a_directory_zip_without_a_header() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(is_dir=True, zip_chunks=[b"PK", b"zip-tail"]),
        recorder=recorder,
    )
    client = _client(app)
    url = _mint(client, community, server, "world").json()["download_url"]

    resp = client.get(url)

    assert resp.status_code == 200
    assert resp.content == b"PKzip-tail"
    assert resp.headers["content-type"] == "application/zip"
    assert 'filename="world.zip"' in resp.headers["content-disposition"]
    # Exactly one audit row, at redemption, with the grant's subject as actor.
    assert [e.operation for e in recorder.events] == [ops.FILE_DOWNLOAD]
    assert recorder.events[0].actor_id == _user.id.value


def test_minted_file_url_downloads_a_single_file_without_a_header() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(is_dir=False, file_content=b"level-bytes"),
        recorder=recorder,
    )
    client = _client(app)
    url = _mint(client, community, server, "level.dat").json()["download_url"]

    resp = client.get(url)

    assert resp.status_code == 200
    assert resp.content == b"level-bytes"
    assert 'filename="level.dat"' in resp.headers["content-disposition"]
    assert [e.operation for e in recorder.events] == [ops.FILE_DOWNLOAD]
    assert recorder.events[0].actor_id == _user.id.value


def test_file_grant_redeemed_download_matches_the_bearer_response() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True, allow=True, download=_FakeDownload(is_dir=True, zip_chunks=[b"PK"])
    )
    client = _client(app)

    with_bearer = client.get(
        _url(community, server, "/download"),
        params={"path": "world"},
        headers=_bearer(),
    )
    with_grant = client.get(_file_grant_url(community, server, "world", subject=_user))

    assert with_grant.status_code == with_bearer.status_code == 200
    assert with_grant.content == with_bearer.content
    for header in ("content-type", "content-disposition"):
        assert with_grant.headers[header] == with_bearer.headers[header]


def test_file_grant_is_rejected_on_another_path() -> None:
    # The binding is exact string equality (fail-closed): a grant for `world`
    # redeems `world` and nothing else, not even another spelling of it.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, file_download_grant_resource(community, server, "world")
    )

    other_path = client.get(
        _url(community, server, "/download"),
        params={"path": "secrets", "grant": issued.token},
    )
    traversal = client.get(
        _url(community, server, "/download"),
        params={"path": "world/../secrets", "grant": issued.token},
    )

    assert other_path.status_code == 401
    assert traversal.status_code == 401


def test_file_grant_is_rejected_under_another_server_or_community() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, file_download_grant_resource(community, server, "world")
    )

    other_server = client.get(
        _url(community, uuid.uuid4(), "/download"),
        params={"path": "world", "grant": issued.token},
    )
    other_community = client.get(
        _url(uuid.uuid4(), server, "/download"),
        params={"path": "world", "grant": issued.token},
    )

    assert other_server.status_code == 401
    assert other_community.status_code == 401


def test_export_grant_is_rejected_at_the_file_download() -> None:
    # The resource prefixes separate the two surfaces.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, export_download_grant_resource(community, server)
    )

    resp = client.get(
        _url(community, server, "/download"),
        params={"path": "world", "grant": issued.token},
    )

    assert resp.status_code == 401


def test_file_grant_is_rejected_at_the_export_download() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, file_download_grant_resource(community, server, "world")
    )

    resp = client.get(
        f"/api/communities/{community}/servers/{server}/export",
        params={"grant": issued.token},
    )

    assert resp.status_code == 401


def test_file_grant_is_rejected_after_its_ttl() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    url = _file_grant_url(community, server, "world", subject=_user)

    _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))

    assert client.get(url).status_code == 401


def test_file_grant_is_not_accepted_as_a_bearer_token() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, file_download_grant_resource(community, server, "world")
    )

    resp = client.get(
        _url(community, server, "/download"),
        params={"path": "world"},
        headers={"Authorization": f"Bearer {issued.token}"},
    )

    assert resp.status_code == 401


def test_access_token_is_not_accepted_as_a_file_grant() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    access = _tokens.issue_access_token(_user.id)

    resp = client.get(
        _url(community, server, "/download"),
        params={"path": "world", "grant": access},
    )

    assert resp.status_code == 401


def test_file_grant_loses_to_a_permission_revoked_after_issuance() -> None:
    # The grant proves identity, never authority: authorization is decided afresh.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=False, download=_FakeDownload(is_dir=True))
    client = _client(app)

    resp = client.get(_file_grant_url(community, server, "world", subject=_user))

    assert resp.status_code == 403


def test_file_grant_loses_to_a_membership_removed_after_issuance() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=False, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)

    resp = client.get(_file_grant_url(community, server, "world", subject=_user))

    assert resp.status_code == 404


def test_file_grant_for_a_deactivated_subject_is_rejected() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        subject=make_user(active=False),
        download=_FakeDownload(is_dir=True),
    )
    client = _client(app)

    resp = client.get(_file_grant_url(community, server, "world", subject=_user))

    assert resp.status_code == 401


def test_file_download_without_any_credential_is_401() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)

    resp = client.get(_url(community, server, "/download"), params={"path": "world"})

    assert resp.status_code == 401


# The file download shares one download-cookie mechanism with the backup and export
# downloads (``require_download_access`` + ``download_cookie``), and the property matrix
# is pinned once in test_backup_endpoints.py. What is per-route here is the Path scope —
# which cannot name the ``?path=`` this route is keyed by, so two paths on one server
# share a cookie slot — and that the retry of *this* URL resumes.


def _file_cookie_header(
    community: uuid.UUID, server: uuid.UUID, path: str
) -> dict[str, str]:
    value = _tokens.issue_download_cookie(
        _user.id, file_download_grant_resource(community, server, path)
    )
    return {"Cookie": f"{DOWNLOAD_COOKIE_NAME}={value}"}


def test_file_grant_redemption_sets_a_path_scoped_cookie() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)

    resp = client.get(_file_grant_url(community, server, "world", subject=_user))

    assert resp.status_code == 200
    cookie = next(
        h
        for h in resp.headers.get_list("set-cookie")
        if h.startswith(f"{DOWNLOAD_COOKIE_NAME}=")
    )
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=strict" in cookie
    # The query string is not part of a cookie's Path, so the scope is the route.
    assert f"Path={_url(community, server, '/download')}" in cookie
    # RFC 6265 Section 3 leaves a Set-Cookie response cacheable, so without this
    # header a shared cache could replay the credential to a second client.
    assert resp.headers["cache-control"] == "no-store"


def test_expired_file_grant_is_retried_with_the_cookie() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    url = _file_grant_url(community, server, "world", subject=_user)

    _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))

    assert client.get(url).status_code == 401
    resumed = client.get(url, headers=_file_cookie_header(community, server, "world"))
    assert resumed.status_code == 200


def test_file_cookie_is_rejected_on_another_path() -> None:
    # The Path attribute cannot separate two downloads on one server, so the
    # signed resource claim is the whole boundary here: a cookie minted for
    # ``world`` opens nothing else, even at the identical URL path.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)

    resp = client.get(
        _url(community, server, "/download"),
        params={"path": "plugins"},
        headers=_file_cookie_header(community, server, "world"),
    )

    assert resp.status_code == 401


def test_file_cookie_is_rejected_under_another_server_or_community() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)
    headers = _file_cookie_header(community, server, "world")

    other_server = client.get(
        _url(community, uuid.uuid4(), "/download"),
        params={"path": "world"},
        headers=headers,
    )
    other_community = client.get(
        _url(uuid.uuid4(), server, "/download"),
        params={"path": "world"},
        headers=headers,
    )

    assert other_server.status_code == 401
    assert other_community.status_code == 401


@pytest.mark.parametrize(("path", "is_dir"), [("world", True), ("level.dat", False)])
def test_file_download_declares_no_store_under_every_credential(
    path: str, is_dir: bool
) -> None:
    # The header belongs to the response being a per-user body, not to the
    # credential that fetched it, and both branches -- the directory zip and the
    # single file -- are one such body. A cookie-authenticated request in
    # particular carries no Authorization, so RFC 9111 Section 3.5's default
    # protection from shared caches does not cover it.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(
            is_dir=is_dir, zip_chunks=[b"PK"], file_content=b"level-bytes"
        ),
    )
    client = _client(app)
    url = _url(community, server, "/download")

    with_bearer = client.get(url, params={"path": path}, headers=_bearer())
    with_cookie = client.get(
        url, params={"path": path}, headers=_file_cookie_header(community, server, path)
    )
    # Last, because redeeming a grant mints the cookie into the client's jar.
    with_grant = client.get(_file_grant_url(community, server, path, subject=_user))

    for resp in (with_bearer, with_cookie, with_grant):
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"


# A download client asks HEAD first, to learn what the transfer would be before starting
# it. Pinned per credential and per branch: the gate is what an auth change could
# silently drop a route from.


@pytest.mark.parametrize(("path", "is_dir"), [("world", True), ("level.dat", False)])
def test_file_head_answers_the_gets_headers_under_every_credential(
    path: str, is_dir: bool
) -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(
            is_dir=is_dir, zip_chunks=[b"PK"], file_content=b"level-bytes"
        ),
    )
    client = _client(app)
    url = _url(community, server, "/download")
    cookie = _file_cookie_header(community, server, path)
    # Last, because redeeming a grant mints the cookie into the client's jar.
    grant_url = _file_grant_url(community, server, path, subject=_user)

    probes = [
        client.head(url, params={"path": path}, headers=_bearer()),
        client.head(url, params={"path": path}, headers=cookie),
        client.head(grant_url),
    ]
    served = client.get(url, params={"path": path}, headers=_bearer())

    for resp in probes:
        assert resp.status_code == served.status_code == 200
        # A HEAD carries the GET's headers and none of its bytes.
        assert resp.content == b""
        for name in ("content-type", "content-disposition", "cache-control"):
            assert resp.headers[name] == served.headers[name], name
        if is_dir:
            # The directory zip is built incrementally, so the GET declares no
            # length; a probe that answered "0" would tell the client it is
            # empty. Asserted as an absence, not as equality with the GET's own
            # absent header — that comparison is None == None and can never fail.
            assert "content-length" not in resp.headers
            assert "content-length" not in served.headers
        else:
            assert resp.headers["content-length"] == served.headers["content-length"]


@pytest.mark.parametrize(("path", "is_dir"), [("world", True), ("level.dat", False)])
def test_file_head_neither_opens_the_download_nor_records_one(
    path: str, is_dir: bool
) -> None:
    # The probe answers without opening the bytes, and a probe is not a download, so it
    # records nothing: an audited HEAD would inflate the file:download count.
    community, server = uuid.uuid4(), uuid.uuid4()
    download = _FakeDownload(
        is_dir=is_dir, zip_chunks=[b"PK"], file_content=b"level-bytes"
    )
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, download=download, recorder=recorder)
    client = _client(app)

    resp = client.head(
        _url(community, server, "/download"), params={"path": path}, headers=_bearer()
    )

    assert resp.status_code == 200
    # Only the cheap probes ran: never dir_zip, never file_stream.
    assert download.calls == (["is_dir"] if is_dir else ["is_dir", "file_size"])
    assert recorder.events == []


@pytest.mark.parametrize("params", [{}, {"path": "."}], ids=["no-path", "dot"])
def test_file_head_names_the_working_set_root_root_zip(
    params: dict[str, str],
) -> None:
    # The default path is ".", whose basename is "." itself, and a browser saves "..zip"
    # as "zip": the root's zip takes a name of its own.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))

    resp = _client(app).head(
        _url(community, server, "/download"), params=params, headers=_bearer()
    )

    assert resp.status_code == 200
    assert (
        resp.headers["content-disposition"]
        == "attachment; filename=\"root.zip\"; filename*=UTF-8''root.zip"
    )


@pytest.mark.parametrize(
    "path", ["world/level.dat/.", "world/level.dat/"], ids=["slash-dot", "slash"]
)
async def test_file_head_names_and_sizes_a_file_path_as_the_store_resolves_it(
    path: str,
) -> None:
    # The store resolves both spellings to world/level.dat, so the name and the
    # Content-Length must come from that path, not from the raw string.
    community, server = uuid.uuid4(), uuid.uuid4()
    app, file_store, _ = _real_download_app(community, server, RecordingAuditRecorder())
    await _seed_level_dat(file_store, community, server)

    resp = _client(app).head(
        _url(community, server, "/download"), params={"path": path}, headers=_bearer()
    )

    assert resp.status_code == 200
    assert (
        resp.headers["content-disposition"]
        == "attachment; filename=\"level.dat\"; filename*=UTF-8''level.dat"
    )
    assert resp.headers["content-length"] == str(len(b"level-bytes"))


def test_file_head_of_a_running_server_is_409_and_records_nothing() -> None:
    # The GET records file:download DENIED here; the probe does not, for the same
    # reason it does not record a success — it is not a download attempt.
    community, server = uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=ServerFilesUnsettledError("x")),
        recorder=recorder,
    )
    client = _client(app)

    resp = client.head(
        _url(community, server, "/download"),
        params={"path": "world"},
        headers=_bearer(),
    )

    assert resp.status_code == 409
    assert recorder.events == []


def _download_credential(
    kind: str, community: uuid.UUID, server: uuid.UUID, path: str
) -> tuple[str, dict[str, str] | None, dict[str, str]]:
    """The download URL, query and headers for one of the three transports.

    The grant URL already carries the ``?path=`` it was bound to, so its query is
    ``None`` rather than an empty dict — httpx drops the URL's own parameters when
    a ``params`` mapping is passed.
    """

    url = _url(community, server, "/download")
    if kind == "bearer":
        return url, {"path": path}, _bearer()
    if kind == "cookie":
        return url, {"path": path}, _file_cookie_header(community, server, path)
    return _file_grant_url(community, server, path, subject=_user), None, {}


@pytest.mark.parametrize("kind", ["bearer", "cookie", "grant"])
@pytest.mark.parametrize(
    ("member", "allow", "error", "expected"),
    [
        (True, True, None, 200),
        (False, True, None, 404),
        (True, False, None, 403),
        (True, True, ServerFileNotFoundError("x"), 404),
        (True, True, InvalidFilePathError("x", reason="symlink_refused"), 422),
        (True, True, ServerFilesUnsettledError("x"), 409),
    ],
)
def test_file_head_is_answered_exactly_like_the_get(
    kind: str, member: bool, allow: bool, error: Exception | None, expected: int
) -> None:
    # A HEAD that skipped or weakened a check would be a security defect, not a
    # convenience gap. Every credential must be refused on the probe exactly
    # where it is refused on the download.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=member, allow=allow, download=_FakeDownload(is_dir=True, error=error)
    )
    url, params, headers = _download_credential(kind, community, server, "world")

    probed = _client(app).head(url, params=params, headers=headers)
    served = _client(app).get(url, params=params, headers=headers)

    assert probed.status_code == served.status_code == expected


def test_file_head_without_credentials_is_401() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(is_dir=True))
    client = _client(app)

    resp = client.head(_url(community, server, "/download"), params={"path": "world"})

    assert resp.status_code == 401


# The 422 contract the Web UI reads (``platform_managed_key`` plus the offending
# ``key``) is pinned on the routes besides the PUT that can refuse a change to the root
# server.properties.


def test_delete_platform_managed_key_is_422_naming_the_key() -> None:
    app = _app(
        member=True,
        allow=True,
        delete=_FakeUseCase(error=PlatformManagedKeyError("rcon.password")),
    )
    client = _client(app)
    resp = client.delete(
        _url(uuid.uuid4(), uuid.uuid4()), params={"path": "server.properties"}
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["reason"] == "platform_managed_key"
    assert body["key"] == "rcon.password"


def test_rename_platform_managed_key_is_422_naming_the_key() -> None:
    app = _app(
        member=True,
        allow=True,
        rename=_FakeUseCase(error=PlatformManagedKeyError("rcon.password")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "server.properties", "to": "server.properties.bak"},
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["reason"] == "platform_managed_key"
    assert body["key"] == "rcon.password"


def test_rename_oversized_properties_source_is_413() -> None:
    # The rename-onto-server.properties guard caps the source it compares, so the
    # route must answer 413 rather than let a FileTooLargeError escape as a 500.
    app = _app(
        member=True, allow=True, rename=_FakeUseCase(error=FileTooLargeError("x"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "huge.bin", "to": "server.properties"},
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"


def test_upload_platform_managed_key_is_422_naming_the_key() -> None:
    app = _app(
        member=True,
        allow=True,
        upload=_FakeUpload(error=PlatformManagedKeyError("server-port")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        params={"path": "."},
        files={"file": ("server.properties", b"x", "text/plain")},
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["reason"] == "platform_managed_key"
    assert body["key"] == "server-port"


def test_rollback_platform_managed_key_is_422_naming_the_key() -> None:
    app = _app(
        member=True,
        allow=True,
        rollback=_FakeUseCase(error=PlatformManagedKeyError("server-port")),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": "server.properties"},
        json={"version_id": "v1"},
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["reason"] == "platform_managed_key"
    assert body["key"] == "server-port"


def test_delete_symlink_refused_renders_invalid_path() -> None:
    # The DELETE route deliberately does NOT forward exc.reason (unlike the PUT and
    # rename routes): a refused path is one 422 invalid_path whatever refused it. So a
    # symlink standing in for the root server.properties — which the platform-key guard
    # refuses rather than unlinks — renders invalid_path, not symlink_refused. Pinned so
    # the choice is deliberate.
    app = _app(
        member=True,
        allow=True,
        delete=_FakeUseCase(error=InvalidFilePathError("x", reason="symlink_refused")),
    )
    client = _client(app)
    resp = client.delete(
        _url(uuid.uuid4(), uuid.uuid4()), params={"path": "server.properties"}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_path"


def test_rollback_oversized_version_is_413() -> None:
    # FileTooLargeError is reachable from rollback: it reads the retained version of the
    # root server.properties to compare it, and refuses one past the edit cap. Without
    # this mapping it escapes as a 500.
    app = _app(
        member=True, allow=True, rollback=_FakeUseCase(error=FileTooLargeError("x"))
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rollback"),
        params={"path": "server.properties"},
        json={"version_id": "v1"},
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"


# A directory at the root server.properties path is refused with 422
# ``platform_managed_path``, pinned per route so the Web UI's switch on ``reason`` sees
# the same contract from the make-dir and the directory rename.


def test_mkdir_at_root_properties_path_is_422_platform_managed_path() -> None:
    app = _app(
        member=True,
        allow=True,
        mkdir=_FakeUseCase(
            error=InvalidFilePathError(
                "server.properties", reason="platform_managed_path"
            )
        ),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/directories"),
        params={"path": "server.properties"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_path"


def test_rename_dir_onto_root_properties_path_is_422_platform_managed_path() -> None:
    app = _app(
        member=True,
        allow=True,
        rename=_FakeUseCase(
            error=InvalidFilePathError(
                "server.properties", reason="platform_managed_path"
            )
        ),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "staged", "to": "server.properties"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_path"


# The write / upload / file-rename family reaches that directory too, by creating the
# destination's parents. Same 422 ``platform_managed_path``.


def test_write_under_root_properties_path_is_422_platform_managed_path() -> None:
    app = _app(
        member=True,
        allow=True,
        write=_FakeUseCase(
            error=InvalidFilePathError(
                "server.properties", reason="platform_managed_path"
            )
        ),
    )
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4()),
        params={"path": "server.properties/notes.txt"},
        json={"content_base64": base64.b64encode(b"x").decode()},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_path"


def test_rename_file_under_root_properties_path_is_422_platform_managed_path() -> None:
    app = _app(
        member=True,
        allow=True,
        rename=_FakeUseCase(
            error=InvalidFilePathError(
                "server.properties", reason="platform_managed_path"
            )
        ),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/rename"),
        json={"from": "ops.json", "to": "server.properties/ops.json"},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_path"


def test_upload_under_root_properties_path_is_422_platform_managed_path() -> None:
    app = _app(
        member=True,
        allow=True,
        upload=_FakeUpload(
            error=InvalidFilePathError(
                "server.properties", reason="platform_managed_path"
            )
        ),
    )
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        params={"path": "server.properties"},
        files={"file": ("notes.txt", b"x", "text/plain")},
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_path"


# The content directory is guarded while it is a directory. A regular file at
# its name holds no managed jar and is in the way of every one, so the Files
# tab's delete and rename clear it, on either backend. Through the real routes,
# DeleteFile / RenameFile and Storage, for a Fabric server's ``mods``.


async def _content_dir_client(
    backend: str, shape: str, tmp_path: Path
) -> tuple[TestClient, StorageFileStoreAdapter, uuid.UUID, uuid.UUID]:
    community, server = uuid.uuid4(), uuid.uuid4()
    fabric = _stopped_server(community, server)
    fabric.server_type = ServerType.FABRIC
    uow = FakeUnitOfWork()
    uow.servers.seed(fabric)
    file_store = StorageFileStoreAdapter(
        storage=FsStorage(tmp_path)
        if backend == "fs"
        else ObjectStorage(fake_s3_factory(FakeS3Store()))
    )
    await file_store.write_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="mods" if shape == "file" else "mods/fabric-api.jar",
        content=b"in the way",
    )
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_delete_file] = lambda: DeleteFile(
        uow=uow, file_store=file_store
    )
    app.dependency_overrides[get_rename_file] = lambda: RenameFile(
        uow=uow, file_store=file_store
    )
    return _client(app), file_store, community, server


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize("shape", ["file", "dir"])
async def test_deleting_the_content_dir_name_is_refused_only_for_a_directory(
    backend: str, shape: str, tmp_path: Path
) -> None:
    client, file_store, community, server = await _content_dir_client(
        backend, shape, tmp_path
    )

    resp = client.delete(_url(community, server), params={"path": "mods"})

    if shape == "file":
        assert resp.status_code == 204
    else:
        assert resp.status_code == 409
        assert resp.json()["reason"] == "content_dir_protected"
    assert await file_store.path_exists(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="mods",
    ) == (shape == "dir")


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize("shape", ["file", "dir"])
async def test_renaming_the_content_dir_name_is_refused_only_for_a_directory(
    backend: str, shape: str, tmp_path: Path
) -> None:
    client, file_store, community, server = await _content_dir_client(
        backend, shape, tmp_path
    )

    resp = client.post(
        _url(community, server, "/rename"), json={"from": "mods", "to": "mods.old"}
    )

    if shape == "file":
        assert resp.status_code == 204
        assert (
            await file_store.read_file(
                community_id=ServerCommunityId(community),
                server_id=ServerScopeId(server),
                rel_path="mods.old",
            )
            == b"in the way"
        )
    else:
        assert resp.status_code == 409
        assert resp.json()["reason"] == "content_dir_protected"
    assert await file_store.path_exists(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="mods",
    ) == (shape == "dir")


def _outage() -> ServerFileStorageUnavailableError:
    return ServerFileStorageUnavailableError("x")


_Request = tuple[str, str, dict[str, object]]

# Every route whose store outage is answered 503: the reads, which leave nothing behind,
# and the writes, whose repeat finishes the change or answers a 404 or a 409 showing
# what stands. Each entry is the ``_app`` keyword naming the use case, then the request
# that reaches it.
_OUTAGE_503_ROUTES: dict[str, tuple[str, _Request]] = {
    "list": ("list_", ("GET", "", {"params": {"path": ".", "list": "true"}})),
    "read": ("read", ("GET", "", {"params": {"path": "f"}})),
    "write": (
        "write",
        ("PUT", "", {"params": {"path": "f"}, "json": {"content_base64": ""}}),
    ),
    "history": ("history", ("GET", "/history", {"params": {"path": "f"}})),
    "version": (
        "version",
        ("GET", "/version", {"params": {"path": "f", "version_id": "v1"}}),
    ),
    "mkdir": ("mkdir", ("POST", "/directories", {"params": {"path": "d"}})),
    "search": ("search", ("POST", "/search", {"json": {"query": "x"}})),
    "rename": ("rename", ("POST", "/rename", {"json": {"from": "a", "to": "b"}})),
    "delete": ("delete", ("DELETE", "", {"params": {"path": "f"}})),
    "rollback": (
        "rollback",
        ("POST", "/rollback", {"params": {"path": "f"}, "json": {"version_id": "v1"}}),
    ),
}


@pytest.mark.parametrize("route", sorted(_OUTAGE_503_ROUTES))
def test_store_outage_is_503_storage_unavailable(route: str) -> None:
    keyword, (method, suffix, kwargs) = _OUTAGE_503_ROUTES[route]
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        recorder=recorder,
        **{keyword: _FakeUseCase(error=_outage())},  # type: ignore[arg-type]
    )
    client = _client(app)

    resp = client.request(method, _url(uuid.uuid4(), uuid.uuid4(), suffix), **kwargs)  # type: ignore[arg-type]

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    # Not a refusal and not a success: nothing is recorded, as for a
    # disconnected worker.
    assert recorder.events == []


def test_upload_store_outage_is_503_storage_unavailable() -> None:
    app = _app(member=True, allow=True, upload=_FakeUpload(error=_outage()))
    client = _client(app)

    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), "/upload"),
        params={"path": "."},
        files={"file": ("f", b"x", "application/octet-stream")},
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


@pytest.mark.parametrize("path", ["world", "."])
def test_download_grant_store_outage_is_503_storage_unavailable(path: str) -> None:
    """The mint answers what the download would. The root included: its pre-flight asks
    the store too, so the mint does not hand out a URL whose download is a 503. Through
    the real DownloadFile."""

    community, server = uuid.uuid4(), uuid.uuid4()
    app, _, faults = _real_download_app(community, server, RecordingAuditRecorder())
    faults.always()

    resp = _mint(_client(app), community, server, path)

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_download_probe_store_outage_is_503_storage_unavailable(method: str) -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=_outage()),
        recorder=recorder,
    )
    client = _client(app)

    resp = client.request(
        method,
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "f"},
        headers=_bearer(),
    )

    assert resp.status_code == 503
    assert recorder.events == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_a_rename_whose_subtree_cannot_be_measured_answers_as_a_failed_move(
    tmp_path: Path,
) -> None:
    """A growing rename measures the moved subtree first. A directory below it the walk
    cannot open is a standing fault, so it answers the 500 a standing fault answers on
    every route, not the outage's 503. Through the real route, RenameFile and fs
    Storage."""

    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    storage = FsStorage(tmp_path)
    file_store = StorageFileStoreAdapter(storage=storage)
    asyncio.run(
        file_store.write_file(
            community_id=ServerCommunityId(community),
            server_id=ServerScopeId(server),
            rel_path="a/locked/f",
            content=b"x",
        )
    )
    app = _real_write_app(tmp_path, community, server)
    app.dependency_overrides[get_rename_file] = lambda: RenameFile(  # type: ignore[attr-defined]
        uow=uow, file_store=file_store
    )
    client = enter_client(TestClient(app, raise_server_exceptions=False))  # type: ignore[arg-type]
    current = tmp_path / "communities" / str(community) / "servers" / str(server)
    locked = (current / "current").resolve() / "a" / "locked"

    locked.chmod(0)
    try:
        refused = client.post(
            _url(community, server, "/rename"), json={"from": "a", "to": "longer"}
        )
    finally:
        locked.chmod(0o755)
    moved = client.post(
        _url(community, server, "/rename"), json={"from": "a", "to": "longer"}
    )

    assert refused.status_code == 500
    assert refused.json()["reason"] == "internal_error"
    assert moved.status_code == 204


def test_a_device_fault_reading_a_file_on_fs_is_503_storage_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient device fault on the fs backend is the store outage the object backend
    reports, not an opaque 500. Through the real route, ReadFile and fs Storage."""

    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path))
    asyncio.run(
        file_store.write_file(
            community_id=ServerCommunityId(community),
            server_id=ServerScopeId(server),
            rel_path="server.properties",
            content=b"motd=x\n",
        )
    )
    app = _app(member=True, allow=True)
    app.dependency_overrides[get_read_file] = lambda: ReadFile(  # type: ignore[attr-defined]
        uow=uow,
        control_plane=None,  # type: ignore[arg-type]
        file_store=file_store,
    )
    client = enter_client(TestClient(app, raise_server_exceptions=False))  # type: ignore[arg-type]

    def _eio(*args: object) -> object:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(fs_adapter, "_open_readable_sync", _eio)
    resp = client.get(_url(community, server), params={"path": "server.properties"})

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


@pytest.mark.parametrize("is_dir", [False, True])
def test_download_whose_target_vanished_after_the_probe_is_404(is_dir: bool) -> None:
    """The probe saw the path; the download's own stream, opened afterwards, does not
    find it. The stream is begun before the headers, so the miss is a 404 and not a body
    cut off after the 200 and its Content-Length."""

    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(
            is_dir=is_dir,
            file_content=b"level",
            stream_error=ServerFileNotFoundError("x"),
        ),
        recorder=recorder,
    )
    client = _client(app)

    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "world"},
        headers=_bearer(),
    )

    assert resp.status_code == 404
    # Nothing left the system, so no download is recorded.
    assert recorder.events == []


@pytest.mark.parametrize("is_dir", [False, True])
def test_download_whose_store_fails_on_open_is_503(is_dir: bool) -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(
            is_dir=is_dir, file_content=b"level", stream_error=_outage()
        ),
        recorder=recorder,
    )
    client = _client(app)

    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "world"},
        headers=_bearer(),
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert recorder.events == []


class _FailingRecorder(RecordingAuditRecorder):
    async def record(self, event: object) -> None:
        raise RuntimeError("audit store down")


@pytest.mark.parametrize("is_dir", [False, True])
def test_download_closes_its_begun_stream_when_the_audit_write_fails(
    is_dir: bool,
) -> None:
    """The one exit between beginning the stream and handing it to a response.
    No response will consume the stream, so the route closes it rather than
    leaving the descriptor or reader lease it holds to the garbage collector."""

    download = _FakeDownload(is_dir=is_dir, file_content=b"level-bytes")
    app = _app(member=True, allow=True, download=download, recorder=_FailingRecorder())
    client = _client(app)

    resp = client.get(
        _url(uuid.uuid4(), uuid.uuid4(), "/download"),
        params={"path": "world"},
        headers=_bearer(),
    )

    assert resp.status_code == 500
    assert download.stream_closed


class _AfterProbeFileStore(StorageFileStoreAdapter):
    """The real seam, with a hook between the download's probe and its open.

    ``DownloadFile.is_dir`` confirms a file by opening a stream of its own and closing
    it; the download then opens a second one. ``before_download_open`` runs just before
    that second open.
    """

    def __init__(self, storage: ObjectStorage) -> None:
        super().__init__(storage=storage)
        self.opens = 0
        self.before_download_open: Callable[[], Awaitable[None]] | None = None

    def open_file_stream(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerScopeId,
        rel_path: str,
    ) -> AsyncIterator[bytes]:
        self.opens += 1
        inner = super().open_file_stream(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )
        if self.opens != 2 or self.before_download_open is None:
            return inner
        return self._hooked(self.before_download_open, inner)

    async def _hooked(
        self, hook: Callable[[], Awaitable[None]], inner: AsyncIterator[bytes]
    ) -> AsyncIterator[bytes]:
        await hook()
        async for chunk in inner:
            yield chunk


def _real_download_app(
    community: uuid.UUID, server: uuid.UUID, recorder: RecordingAuditRecorder
) -> tuple[FastAPI, _AfterProbeFileStore, Faults]:
    """Wire the download route to a REAL DownloadFile over real object Storage."""

    faults = Faults()
    file_store = _AfterProbeFileStore(
        ObjectStorage(faulty_s3_factory(FakeS3Store(), faults))
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    _app(member=True, allow=True, recorder=recorder)
    app = _shared_app
    app.dependency_overrides[get_download_file] = lambda: DownloadFile(
        uow=uow, file_store=file_store
    )
    return app, file_store, faults


async def _seed_level_dat(
    file_store: StorageFileStoreAdapter, community: uuid.UUID, server: uuid.UUID
) -> None:
    await file_store.write_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="world/level.dat",
        content=b"level-bytes",
    )


async def test_file_deleted_between_the_probe_and_the_open_is_a_clean_404() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app, file_store, _ = _real_download_app(community, server, recorder)
    await _seed_level_dat(file_store, community, server)

    async def _delete() -> None:
        await file_store.delete_file(
            community_id=ServerCommunityId(community),
            server_id=ServerScopeId(server),
            rel_path="world/level.dat",
        )

    file_store.before_download_open = _delete
    client = _client(app)

    resp = client.get(
        _url(community, server, "/download"),
        params={"path": "world/level.dat"},
        headers=_bearer(),
    )

    assert file_store.opens == 2
    assert resp.status_code == 404
    assert recorder.events == []


async def test_store_failing_between_the_probe_and_the_open_is_a_clean_503() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app, file_store, faults = _real_download_app(community, server, recorder)
    await _seed_level_dat(file_store, community, server)

    async def _go_down() -> None:
        faults.always()

    file_store.before_download_open = _go_down
    client = _client(app)

    resp = client.get(
        _url(community, server, "/download"),
        params={"path": "world/level.dat"},
        headers=_bearer(),
    )

    assert file_store.opens == 2
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert recorder.events == []


async def test_download_releases_the_store_when_the_audit_write_fails() -> None:
    """The same exit end to end, over the production adapters: after the failed
    request the store holds no reader lease and no open client. (That the close
    is immediate rather than a finalizer's doing is pinned at the seam, in
    ``test_file_store_storage_unavailable.py`` — by the time a test client has
    its response back, finalizers have had their turn too.)"""

    community, server = uuid.uuid4(), uuid.uuid4()
    app, file_store, faults = _real_download_app(community, server, _FailingRecorder())
    await _seed_level_dat(file_store, community, server)
    storage = file_store._storage
    assert isinstance(storage, ObjectStorage)
    client = _client(app)

    for path in ("world/level.dat", "world"):
        resp = client.get(
            _url(community, server, "/download"),
            params={"path": path},
            headers=_bearer(),
        )

        assert resp.status_code == 500
        assert storage._leases == {}
        assert faults.open_clients == 0


# The upload reads the part where the request spooled it, a chunk at a time, and an
# extract decompresses each member into one temporary file and writes it from there. The
# member holds random bytes, so the upload is as large as what it holds.

_STREAMED_BYTES = 48 * 1024 * 1024
# The most the upload may hold at once: a few of its 1 MiB reads, the archive
# readers' buffers, and the multipart parser's own buffer.
_STREAMED_PEAK = 12 * 1024 * 1024


def _as_is(payload: Path, data: bytes) -> None:
    payload.write_bytes(data)


def _zipped(payload: Path, data: bytes) -> None:
    with zipfile.ZipFile(payload, "w") as zf:
        zf.writestr("big.bin", data)


def _tar_gzipped(payload: Path, data: bytes) -> None:
    info = tarfile.TarInfo("big.bin")
    info.size = len(data)
    with tarfile.open(payload, "w:gz", compresslevel=1) as tf:
        tf.addfile(info, io.BytesIO(data))


@pytest.mark.parametrize(
    ("filename", "build", "extract"),
    [
        pytest.param("big.bin", _as_is, False, id="file"),
        pytest.param("big.zip", _zipped, True, id="zip-extract"),
        pytest.param("big.tar.gz", _tar_gzipped, True, id="tar-gz-extract"),
    ],
)
async def test_an_upload_is_written_from_its_spool(
    filename: str,
    build: Callable[[Path, bytes], None],
    extract: bool,
    shared_app: FastAPI,
    body_credential: dict[str, str],
    tmp_path: Path,
) -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_stopped_server(community, server))
    file_store = StorageFileStoreAdapter(storage=FsStorage(tmp_path / "store"))
    upload = UploadFile(uow=uow, file_store=file_store)
    app = cast(FastAPI, _app(member=True, allow=True))
    app.dependency_overrides[get_upload_file] = lambda: upload
    data = random.randbytes(_STREAMED_BYTES)
    payload = tmp_path / filename
    build(payload, data)
    headers, body = multipart_from(payload, filename=filename)

    async with shared_app.router.lifespan_context(shared_app):
        result, peak = await traced_peak(
            _request(
                app,
                "POST",
                _url(community, server, "/upload"),
                body,
                headers={**headers, **body_credential},
                query=f"extract={str(extract).lower()}",
            )
        )

    assert result.status == 204, result.body
    assert peak < _STREAMED_PEAK, peak
    written = await file_store.read_file(
        community_id=ServerCommunityId(community),
        server_id=ServerScopeId(server),
        rel_path="big.bin",
    )
    assert written == data
