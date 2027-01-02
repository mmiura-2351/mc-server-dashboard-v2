"""Endpoint tests for the server-backups router (Section 6.11).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases and authorization Ports faked (NFR-TEST-1, no database). Verifies:

- the two-layer gate per route (non-member -> 404, member-without-permission ->
  403, authorized member -> 2xx);
- the servers-backup-error -> HTTP-code mapping (missing 404, unsettled 409,
  restore-running 409, worker-down 503, store-down 503 on every route that
  reaches the object store before a response body starts);
- create records the acting user (created_by passed through);
- list shape.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import errno
import hashlib
import io
import logging
import os
import random
import tarfile
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol, cast

import asyncpg
import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api import http_body_limit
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
    get_clear_backup_retention,
    get_create_backup,
    get_current_user,
    get_delete_backup,
    get_download_backup,
    get_global_backup_statistics,
    get_list_backups,
    get_membership_visibility,
    get_permission_checker,
    get_restore_backup,
    get_server_backup_statistics,
    get_set_backup_retention,
    get_settings,
    get_token_service,
    get_upload_backup,
)
from mc_server_dashboard_api.download_cookie import DOWNLOAD_COOKIE_NAME
from mc_server_dashboard_api.http_body_limit import (
    ANONYMOUS_MAX_REQUEST_BODY_BYTES,
    ANONYMOUS_REASON,
)
from mc_server_dashboard_api.http_streaming import ShortResponseBodyError
from mc_server_dashboard_api.identity.adapters.token_service import JwtTokenService
from mc_server_dashboard_api.identity.application.authenticate_download_grant import (
    AuthenticateDownloadGrant,
)
from mc_server_dashboard_api.identity.application.authenticate_request import (
    AuthenticateRequest,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.adapters.backup_store import (
    StorageBackupStoreAdapter,
)
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.api.backups import restore_backup
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.backups import (
    DownloadBackup,
    ListedBackup,
    PruneScheduledBackups,
    RestoreBackup,
    RestoreResult,
    RetentionPrunes,
    SetBackupRetention,
    UploadBackup,
    download_grant_resource,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
    BackupStatistics,
)
from mc_server_dashboard_api.servers.domain.backup_retention import RetentionPolicy
from mc_server_dashboard_api.servers.domain.backup_store import BackupArchiveStore
from mc_server_dashboard_api.servers.domain.control_plane import (
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupCorruptError,
    BackupNotFoundError,
    BackupRestoreIncompleteError,
    BackupStorageUnavailableError,
    BackupTooLargeError,
    BackupUnreadableError,
    BackupUnsettledError,
    CommandDispatchError,
    FileTooLargeError,
    InvalidBackupArchiveError,
    InvalidFilePathError,
    InvalidRetentionPolicyError,
    LifecycleLockLostError,
    PluginReconcileIncompleteError,
    PortAlreadyTakenError,
    PortRangeExhaustedError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileStorageUnavailableError,
    ServerNotFoundError,
    ServerNotStoppedError,
    ServerPartlyDeletedError,
    UploadBusyError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileStore, VersionOrigin
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
    NullHeldLifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId as ServerCommunityId,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    DesiredState,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
)
from mc_server_dashboard_api.storage.adapters import fs as fs_adapter
from mc_server_dashboard_api.storage.adapters import (
    object_store as object_store_adapter,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import (
    _GENERATION,
    _POINTER,
    ObjectStorage,
)
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import BackupKey
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.client_utils import app_lifespan, enter_client
from tests.core.fakes import server_error
from tests.identity.fakes import FakeClock, FakeUnitOfWork, make_user
from tests.servers import archive_cap_shapes
from tests.servers.fakes import (
    FakeBackupArchiveStore,
    FakeBackupRepository,
    FakeFileStore,
    FakeLifecycleLock,
    FakePluginCacheStore,
    FakePluginRepository,
    FakeServerRepository,
)
from tests.servers.fakes import FakeClock as ServersFakeClock
from tests.servers.fakes import FakeUnitOfWork as ServersFakeUnitOfWork
from tests.servers.streamed_upload import multipart_from, traced_peak
from tests.servers.test_files import (
    _DAMAGE_ONLY_THE_GZIP_END_SHOWS,
    _TAR_GZ_PRODUCERS,
    _tar_gz_with_a_bad_sparse_field,
)
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Faults, deletes_a_file, faulty_s3_factory
from tests.storage.helpers import (
    drain,
    healthy_region_bytes,
    mode_invariant_corrupt_region_bytes,
    read_tar,
    region_targz,
    stream_of,
    tar_stream,
)
from tests.store_ownership import FakeStoreOwnership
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


class _DownloadUseCase(Protocol):
    """The backup-download route's narrow use-case surface."""

    async def resolve(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
        backup_id: BackupId,
    ) -> Backup: ...

    async def archive_size(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
        backup: Backup,
    ) -> int: ...

    def archive_stream(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
        backup: Backup,
        byte_range: tuple[int, int] | None = None,
    ) -> AsyncIterator[bytes]: ...


def _backup(server_id: ServerId) -> Backup:
    return Backup(
        id=BackupId(uuid.uuid4()),
        server_id=server_id,
        storage_ref="ref",
        size_bytes=None,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=uuid.uuid4(),
        created_at=_NOW,
    )


def _client(app: object) -> TestClient:
    return enter_client(TestClient(app))  # type: ignore[arg-type]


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
    subject: User | None = None,
    create: _FakeUseCase | None = None,
    list_: _FakeUseCase | None = None,
    restore: _FakeUseCase | RestoreBackup | None = None,
    delete: _FakeUseCase | None = None,
    download: _DownloadUseCase | None = None,
    upload: _FakeUseCase | None = None,
    statistics: _FakeUseCase | None = None,
    global_statistics: _FakeUseCase | None = None,
    set_retention: _FakeUseCase | SetBackupRetention | None = None,
    clear_retention: _FakeUseCase | None = None,
    recorder: RecordingAuditRecorder | None = None,
    is_admin: bool = False,
) -> object:
    global _clock, _tokens, _user
    app = _shared_app
    app.dependency_overrides.clear()
    _user = subject if subject is not None else make_user(is_platform_admin=is_admin)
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
    # The download route resolves its subject itself (Bearer *or* grant), so it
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
    if create is not None:
        app.dependency_overrides[get_create_backup] = lambda: create
    if list_ is not None:
        app.dependency_overrides[get_list_backups] = lambda: list_
    if restore is not None:
        app.dependency_overrides[get_restore_backup] = lambda: restore
    if delete is not None:
        app.dependency_overrides[get_delete_backup] = lambda: delete
    if download is not None:
        app.dependency_overrides[get_download_backup] = lambda: download
    if upload is not None:
        app.dependency_overrides[get_upload_backup] = lambda: upload
    if statistics is not None:
        app.dependency_overrides[get_server_backup_statistics] = lambda: statistics
    if global_statistics is not None:
        app.dependency_overrides[get_global_backup_statistics] = lambda: (
            global_statistics
        )
    if set_retention is not None:
        app.dependency_overrides[get_set_backup_retention] = lambda: set_retention
    if clear_retention is not None:
        app.dependency_overrides[get_clear_backup_retention] = lambda: clear_retention
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return app


def _stats() -> BackupStatistics:
    return BackupStatistics(
        count=2,
        total_bytes=30,
        unknown_size_count=1,
        newest=_NOW,
        oldest=_NOW,
    )


def _url(community: uuid.UUID, server: uuid.UUID, suffix: str = "") -> str:
    return f"/api/communities/{community}/servers/{server}/backups{suffix}"


def test_non_member_gets_404_on_create() -> None:
    app = _app(member=False, allow=True, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_create() -> None:
    app = _app(member=True, allow=False, create=_FakeUseCase())
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 403


def test_member_without_permission_gets_403_on_delete() -> None:
    app = _app(member=True, allow=False, delete=_FakeUseCase())
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 403


def test_create_returns_201_and_passes_actor() -> None:
    server = ServerId(uuid.uuid4())
    use_case = _FakeUseCase(result=_backup(server))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), server.value))
    assert resp.status_code == 201
    body = resp.json()
    assert body["source"] == "manual"
    # The backup's health is surfaced in the create response.
    assert body["health"] == "healthy"
    # The authorized actor is forwarded as created_by, and source is MANUAL.
    assert use_case.calls[0]["source"] is BackupSource.MANUAL
    assert isinstance(use_case.calls[0]["created_by"], uuid.UUID)
    # A successful create records a backup:create SUCCESS against the new backup.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CREATE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def test_create_unsettled_is_409() -> None:
    use_case = _FakeUseCase(error=BackupUnsettledError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 409
    # A create refused because the server is unsettled records backup:create
    # DENIED against the server (no backup id yet).
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CREATE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_create_nothing_to_archive_is_404() -> None:
    use_case = _FakeUseCase(error=BackupNotFoundError("x"))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 404


def test_create_worker_unavailable_is_503() -> None:
    use_case = _FakeUseCase(error=WorkerUnavailableError("x"))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 503


def test_create_storage_unavailable_is_503_with_reason() -> None:
    # The object store was down mid-archive: a transient backend fault, so 503
    # storage_unavailable, not a generic 500.
    use_case = _FakeUseCase(error=BackupStorageUnavailableError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    # No Retry-After: nothing in the request path knows when the store recovers.
    assert "Retry-After" not in resp.headers
    # Mirrors the worker-down path: an ERROR against the server (no backup id).
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CREATE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_create_that_lost_the_lifecycle_lock_is_503_and_audited() -> None:
    # The lock was lost before the backup row's commit: nothing
    # was created, and the create is audited like its other transient failures.
    use_case = _FakeUseCase(error=LifecycleLockLostError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "lifecycle_lock_lost"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CREATE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_create_dispatch_failure_keeps_the_sanitized_reason() -> None:
    # The running-server create dispatches a SnapshotTrigger, which the Worker
    # refuses with BUSY when another mutating command for the id is already in
    # flight (proto/contract/command_error_contract.json, SnapshotTrigger /
    # command_in_flight). command_dispatch.py sanitizes that to ``worker_busy``;
    # the edge must pass it through instead of flattening it to the catch-all,
    # so the client can tell a retryable contention apart from a real failure.
    use_case = _FakeUseCase(error=CommandDispatchError("busy", reason="worker_busy"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 409
    assert resp.json()["reason"] == "worker_busy"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CREATE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_create_unavailable_dispatch_failure_is_503() -> None:
    # The create snapshots only a server observed running, whose Worker takes the
    # running path and asks no leftover guard. A stale observed state can still
    # send it to the stopped-id path, which the Worker refuses UNAVAILABLE while a
    # leftover container may be running against the working set.
    # That is the transient ``worker_unavailable``, rendered 503 like a Worker
    # that did not answer.
    use_case = _FakeUseCase(
        error=CommandDispatchError("leftover", reason="worker_unavailable")
    )
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "worker_unavailable"
    assert [e.outcome for e in recorder.events] == [Outcome.ERROR]


def test_create_unclassified_dispatch_failure_is_command_failed() -> None:
    # A dispatch failure the Worker did not classify (no sanitized reason) keeps
    # the catch-all so the reason stays a closed set.
    use_case = _FakeUseCase(error=CommandDispatchError("boom"))
    app = _app(member=True, allow=True, create=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 409
    assert resp.json()["reason"] == "command_failed"


def test_create_of_a_working_set_too_large_to_archive_is_409() -> None:
    # The working set's archive would be past the decompressed-size cap restore
    # and the upload gate hold a backup to: nothing was written,
    # and the same create succeeds once the working set is smaller.
    use_case = _FakeUseCase(error=BackupTooLargeError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 409
    assert resp.json()["reason"] == "working_set_too_large"
    assert [(e.operation, e.outcome) for e in recorder.events] == [
        (ops.BACKUP_CREATE, Outcome.DENIED)
    ]


def test_create_corrupt_working_set_is_500_with_reason() -> None:
    # The integrity gate refused to archive a structurally corrupt working set: a
    # server-side data fault, surfaced as a 500 with a machine-readable reason, not a
    # 4xx client error.
    use_case = _FakeUseCase(error=BackupCorruptError("x", corrupt_count=3))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 500
    assert resp.json()["reason"] == "working_set_corrupt"
    # The refused-by-gate create records backup:create ERROR; with no backup id
    # yet it targets the server.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CREATE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_list_returns_backups() -> None:
    server = ServerId(uuid.uuid4())
    backup = _backup(server)
    use_case = _FakeUseCase(
        result=[ListedBackup(backup=backup, created_by_username="alice")]
    )
    app = _app(member=True, allow=True, list_=use_case)
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), server.value))
    assert resp.status_code == 200
    backups = resp.json()["backups"]
    assert len(backups) == 1
    # The list response carries each backup's health.
    assert backups[0]["health"] == "healthy"
    # The author's resolved username is surfaced; the raw id stays.
    assert backups[0]["created_by_username"] == "alice"
    assert backups[0]["created_by"] == str(backup.created_by)


def test_list_unresolved_author_username_is_null() -> None:
    # A deleted or null author does not resolve: the username is null and the
    # client falls back to the raw id.
    server = ServerId(uuid.uuid4())
    backup = _backup(server)
    use_case = _FakeUseCase(
        result=[ListedBackup(backup=backup, created_by_username=None)]
    )
    app = _app(member=True, allow=True, list_=use_case)
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), server.value))
    assert resp.status_code == 200
    assert resp.json()["backups"][0]["created_by_username"] is None


def test_list_unknown_server_is_404() -> None:
    use_case = _FakeUseCase(error=ServerNotFoundError("x"))
    app = _app(member=True, allow=True, list_=use_case)
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 404


def test_list_storage_unavailable_is_503_with_reason() -> None:
    # The listing's lazy size backfill probes the store, so an outage decides this
    # route's status too, rather than a 200 with null sizes.
    use_case = _FakeUseCase(error=BackupStorageUnavailableError("x"))
    app = _app(member=True, allow=True, list_=use_case)
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_restore_running_is_409() -> None:
    use_case = _FakeUseCase(error=ServerNotStoppedError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 409
    # A restore refused because the server is running records backup:restore
    # DENIED against the backup.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


_HELD_OR_PARTLY_DELETED = pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerAssignedError, "server_assigned"),
        (ServerPartlyDeletedError, "deletion_incomplete"),
    ],
)


@_HELD_OR_PARTLY_DELETED
def test_a_held_or_partly_deleted_server_is_409_and_denied_on_restore(
    error: type[Exception], reason: str
) -> None:
    # At rest, but the stop still holds its Worker for the final snapshot, which
    # would publish over the restore; or its delete got past its
    # prune. Both are audited as refusals.
    use_case = _FakeUseCase(error=error("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


@_HELD_OR_PARTLY_DELETED
def test_a_held_or_partly_deleted_server_is_409_and_denied_on_create(
    error: type[Exception], reason: str
) -> None:
    # An archive taken now would lack the final snapshot still in flight, or
    # would be of a server only a retried delete can clear.
    use_case = _FakeUseCase(error=error("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, create=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4()))
    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CREATE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_SERVER


def test_restore_unknown_backup_is_404() -> None:
    use_case = _FakeUseCase(error=BackupNotFoundError("x"))
    app = _app(member=True, allow=True, restore=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 404


def test_restore_at_rest_is_204() -> None:
    use_case = _FakeUseCase(result=RestoreResult(forced_corrupt=False, corrupt_count=0))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 204
    # force defaults to False when the query param is absent.
    assert use_case.calls[0]["force"] is False
    # A clean restore records backup:restore SUCCESS against the backup.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def test_restore_corrupt_without_force_is_500_with_reason() -> None:
    # The restore gate refused a corrupt backup without force: a server-side data fault,
    # surfaced as a 500 with a machine-readable reason, as on create.
    use_case = _FakeUseCase(error=BackupCorruptError("x", corrupt_count=3))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 500
    assert resp.json()["reason"] == "working_set_corrupt"
    # The gate-refused restore records backup:restore ERROR against the backup.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def test_restore_unreadable_backup_is_409_with_reason() -> None:
    # The backup's archive could not be read back: nothing can be
    # restored from it, override or not, so the restore is refused as a conflict
    # with the backup's recorded state rather than attempted.
    use_case = _FakeUseCase(error=BackupUnreadableError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore?force=true")
    )
    assert resp.status_code == 409
    assert resp.json()["reason"] == "backup_unreadable"
    # Only a server.properties past 4 MiB is named.
    assert "detail" not in resp.json()
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.DENIED
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def test_restore_storage_unavailable_is_503_with_reason() -> None:
    # The store could not serve the archive back: a transient
    # backend fault, 503 storage_unavailable rather than a generic 500.
    use_case = _FakeUseCase(error=BackupStorageUnavailableError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def _incomplete(cause: Exception, forced_corrupt_count: int = 0) -> Exception:
    # What the use case raises when a step after the publish failed.
    return BackupRestoreIncompleteError(
        "x", cause=cause, forced_corrupt_count=forced_corrupt_count
    )


def test_restore_seed_failure_is_503_with_reason() -> None:
    # The archive published but re-applying the platform-managed
    # server.properties keys afterwards failed: the working set is
    # restored yet not fully seeded, so 503 seed_failed (the create / port-PATCH
    # posture) tells the caller to retry rather than reporting a clean restore
    # over a file that binds a stale port.
    use_case = _FakeUseCase(error=_incomplete(WorkingSetSeedFailedError("x")))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "seed_failed"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def test_restore_incomplete_plugin_reconcile_is_503_with_reason() -> None:
    # The archive published but the restored plugin directory could not be read,
    # so the plugin rows were left as they were. Same posture as the
    # seed failure above: a 503 the caller retries, never a 204 claiming the rows
    # describe the restored working set.
    use_case = _FakeUseCase(error=_incomplete(PluginReconcileIncompleteError("x")))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "plugin_reconcile_incomplete"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


@pytest.mark.parametrize(
    ("cause", "status", "reason"),
    [
        (WorkingSetSeedFailedError("x"), 503, "seed_failed"),
        (PluginReconcileIncompleteError("x"), 503, "plugin_reconcile_incomplete"),
        # A restored Geyser that finds no Bedrock port: the install routes' answers.
        (PortRangeExhaustedError("x"), 503, "bedrock_port_range_exhausted"),
        (PortAlreadyTakenError("uq_server_bedrock_port"), 409, "bedrock_port_taken"),
        # Any other failure after the publish is still the unmapped 500.
        (RuntimeError("database went away"), 500, "internal_error"),
    ],
)
def test_forced_corrupt_restore_failing_after_publication_records_force_restore(
    cause: Exception, status: int, reason: str
) -> None:
    # A forced corrupt backup was published before the follow-up step failed:
    # who force-published it is recorded under the distinct
    # backup:force_restore operation, with the failed request's ERROR outcome,
    # not as a routine backup:restore.
    use_case = _FakeUseCase(error=_incomplete(cause, forced_corrupt_count=2))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = enter_client(TestClient(app, raise_server_exceptions=False))  # type: ignore[arg-type]
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore?force=true")
    )
    assert resp.status_code == status
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


@pytest.mark.parametrize(
    "cause",
    [
        WorkingSetSeedFailedError("x"),
        PluginReconcileIncompleteError("x"),
        PortRangeExhaustedError("x"),
        PortAlreadyTakenError("uq_server_bedrock_port"),
        RuntimeError("unmapped"),
    ],
    ids=["seed", "plugins", "port range", "port taken", "unmapped"],
)
def test_a_failure_after_an_unconfirmed_publish_answers_publish_unknown(
    cause: Exception,
) -> None:
    # The store could not confirm its flip, so the backup may not be live: no step
    # that fails after it may answer with a reason that says it was restored.
    use_case = _FakeUseCase(
        error=BackupRestoreIncompleteError(
            "x", cause=cause, forced_corrupt_count=0, publication_unknown=True
        )
    )
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = enter_client(TestClient(app, raise_server_exceptions=False))  # type: ignore[arg-type]
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore"))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "publish_unknown"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR


# The same identity through the real use case behind the route: a
# failure injected at each step after a forced corrupt publish.

_FORCED_CORRUPT_COUNT = 2


class _FailingQuarantine(FakeBackupRepository):
    async def update_health(self, backup_id: BackupId, health: BackupHealth) -> None:
        raise RuntimeError("database went away")


class _FailingPluginListing(FakePluginRepository):
    async def list_for_server(self, server_id: ServerId) -> list[ServerPlugin]:
        raise RuntimeError("database went away")


def _stopped_server(
    community_id: uuid.UUID, server_id: uuid.UUID, game_port: int | None = None
) -> Server:
    return Server(
        id=ServerId(server_id),
        community_id=ServerCommunityId(community_id),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.FABRIC,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=None,
        created_at=_NOW,
        updated_at=_NOW,
        game_port=game_port,
    )


def _backup_row(server_id: uuid.UUID, storage_ref: str) -> Backup:
    return Backup(
        id=BackupId.new(),
        server_id=ServerId(server_id),
        storage_ref=storage_ref,
        size_bytes=None,
        source=BackupSource.MANUAL,
        health=BackupHealth.HEALTHY,
        created_by=None,
        created_at=_NOW,
    )


def _force_restore_through_the_route(
    *,
    backup_store: BackupArchiveStore,
    file_store: FileStore,
    storage_ref: str,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    backups: FakeBackupRepository | None = None,
    plugins: FakePluginRepository | None = None,
    lifecycle_lock: LifecycleLock | None = None,
    force: bool = True,
    game_port: int | None = None,
    servers: FakeServerRepository | None = None,
    cache: FakePluginCacheStore | None = None,
) -> tuple[httpx2.Response, RecordingAuditRecorder, FakeBackupRepository, Backup]:
    servers = servers if servers is not None else FakeServerRepository()
    servers.seed(_stopped_server(community_id, server_id, game_port))
    backups = backups if backups is not None else FakeBackupRepository()
    backup = _backup_row(server_id, storage_ref)
    backups.seed(backup)
    use_case = RestoreBackup(
        uow=ServersFakeUnitOfWork(servers=servers, backups=backups, plugins=plugins),
        backup_store=backup_store,
        ownership=FakeStoreOwnership(),
        lifecycle_lock=lifecycle_lock or NullLifecycleLock(),
        file_store=file_store,
        cache=cache if cache is not None else FakePluginCacheStore(),
        clock=ServersFakeClock(_NOW),
    )
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = enter_client(TestClient(app, raise_server_exceptions=False))  # type: ignore[arg-type]
    query = "?force=true" if force else ""
    resp = client.post(
        _url(community_id, server_id, f"/{backup.id.value}/restore{query}")
    )
    return resp, recorder, backups, backup


def _corrupt_fake_archive() -> FakeBackupArchiveStore:
    archive = FakeBackupArchiveStore()
    archive.archives.add("ref")
    archive.corrupt_refs.add("ref")
    archive.corrupt_count = _FORCED_CORRUPT_COUNT
    return archive


@pytest.mark.parametrize("backend", ["fs", "object"])
def test_a_restore_refused_for_a_large_server_properties_says_why(
    backend: str, tmp_path: Path
) -> None:
    # A root server.properties past 4 MiB, which the platform's own
    # backup holds when the server wrote one: the 409 names the file and the cap,
    # while the working set and the recorded verdict are any unreadable backup's.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage: Storage = (
        FsStorage(tmp_path)
        if backend == "fs"
        else ObjectStorage(faulty_s3_factory(FakeS3Store(), Faults()))
    )
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))

    async def _seed() -> str:
        handle = await storage.begin_snapshot(*scope)
        await storage.write_snapshot(handle, tar_stream({"keep.txt": b"prior"}))
        await storage.commit_snapshot(handle)
        oversized = {"server.properties": b"#" * (4 * 1024 * 1024 + 1)}
        key = await storage.put_backup(*scope, stream_of(region_targz(oversized)))
        return key.value

    resp, _, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=asyncio.run(_seed()),
        community_id=community_id,
        server_id=server_id,
        force=False,
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "backup_unreadable"
    assert "server.properties" in resp.json()["detail"]
    assert "4194304 bytes" in resp.json()["detail"]
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.UNREADABLE
    live = asyncio.run(drain(storage.open_hydrate_source(*scope)))
    assert read_tar(live) == {"keep.txt": b"prior"}


def _restore_properties_through_the_route(
    backend: str, tmp_path: Path, properties: bytes, game_port: int | None = None
) -> tuple[httpx2.Response, BackupHealth | None, dict[str, bytes]]:
    """Restore a backup holding ``properties`` over a working set holding only
    ``keep.txt``, to a server with ``game_port``; return the answer, the
    backup's recorded health, and the working set after it."""

    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage: Storage = (
        FsStorage(tmp_path)
        if backend == "fs"
        else ObjectStorage(faulty_s3_factory(FakeS3Store(), Faults()))
    )
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))

    async def _seed() -> str:
        handle = await storage.begin_snapshot(*scope)
        await storage.write_snapshot(handle, tar_stream({"keep.txt": b"prior"}))
        await storage.commit_snapshot(handle)
        archive = region_targz({"server.properties": properties})
        key = await storage.put_backup(*scope, stream_of(archive))
        return key.value

    resp, _, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=asyncio.run(_seed()),
        community_id=community_id,
        server_id=server_id,
        force=False,
        game_port=game_port,
    )
    persisted = asyncio.run(backups.get_by_id(backup.id))
    live = asyncio.run(drain(storage.open_hydrate_source(*scope)))
    return resp, None if persisted is None else persisted.health, read_tar(live)


def _at_4_mib_with_keys(password_length: int) -> bytes:
    """A 4 MiB server.properties holding the platform keys of a server on port
    25565, and a password of its own of ``password_length`` characters, which
    the restore keeps."""

    keys = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password="
        + b"p" * password_length
        + b"\n"
    )
    return keys + b"#" * (4 * 1024 * 1024 - len(keys) - 1) + b"\n"


def _at_4_mib_after_a_start() -> bytes:
    """A server.properties holding the platform keys of a server on port 25565,
    which its first start leaves at 4 MiB: it writes the same lines, 109 bytes,
    before and after the file's other lines."""

    keys = (
        b"server-port=25565\nenable-rcon=true\nrcon.port=25575\nrcon.password="
        + b"p" * 43
        + b"\n"
    )
    return keys + b"#" * (4 * 1024 * 1024 - 2 * len(keys) - 1) + b"\n"


@pytest.mark.parametrize("backend", ["fs", "object"])
@pytest.mark.parametrize(
    "properties",
    [b"#" * (4 * 1024 * 1024), _at_4_mib_with_keys(42)],
    ids=["keys_take_it_past_4_mib", "start_seed_takes_it_past_4_mib"],
)
def test_a_restore_the_platform_keys_would_take_past_4_mib_is_refused(
    backend: str, properties: bytes, tmp_path: Path
) -> None:
    # A root server.properties of 4 MiB, which a backup may hold,
    # grows past it once the restore re-applies the platform keys,
    # or once the first start writes its port and RCON lines
    # before and after the file's other lines, and the
    # Worker would refuse to start the server. Refused before the publish, so
    # the working set is the prior one. The cause is this server's keys, not
    # the archive, so the backup is not marked.
    resp, health, live = _restore_properties_through_the_route(
        backend, tmp_path, properties, game_port=25565
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "backup_unreadable"
    assert "server.properties" in resp.json()["detail"]
    assert "4194304 bytes" in resp.json()["detail"]
    assert health is BackupHealth.HEALTHY
    assert live == {"keep.txt": b"prior"}


@pytest.mark.parametrize("backend", ["fs", "object"])
def test_a_restore_whose_server_properties_a_start_leaves_at_4_mib_publishes_it(
    backend: str, tmp_path: Path
) -> None:
    # A file that already carries this server's keys, with a password as long
    # as the one the first start writes, is left as it is by the re-apply, and
    # at 4 MiB by that start, so it restores.
    properties = _at_4_mib_after_a_start()

    resp, health, live = _restore_properties_through_the_route(
        backend, tmp_path, properties, game_port=25565
    )

    assert resp.status_code == 204
    assert health is BackupHealth.HEALTHY
    assert live == {"server.properties": properties}


@pytest.mark.parametrize(
    ("step", "status"),
    [("quarantine", 500), ("properties", 503), ("plugin_listing", 500)],
)
def test_a_failure_after_a_forced_corrupt_publish_records_force_restore(
    step: str, status: int
) -> None:
    file_store = FakeFileStore(fail_write=step == "properties")
    resp, recorder, _, _ = _force_restore_through_the_route(
        backup_store=_corrupt_fake_archive(),
        file_store=file_store,
        storage_ref="ref",
        community_id=uuid.uuid4(),
        server_id=uuid.uuid4(),
        backups=_FailingQuarantine() if step == "quarantine" else None,
        plugins=_FailingPluginListing() if step == "plugin_listing" else None,
    )

    assert resp.status_code == status
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR


class _UnlockFailingLifecycleLock(LifecycleLock):
    """A lock whose exit raises, which the restore survives whatever it raised."""

    @contextlib.asynccontextmanager
    async def _hold(self) -> AsyncIterator[HeldLifecycleLock]:
        try:
            yield NullHeldLifecycleLock()
        finally:
            raise OSError("connection to the lock's database was lost")

    def hold(
        self, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[HeldLifecycleLock]:
        return self._hold()


@pytest.mark.parametrize(
    ("corrupt", "fail_properties", "status", "operation"),
    [
        # The forced corrupt publish otherwise succeeded: the lock's release is
        # the only failure, still after the publish.
        (True, False, 500, ops.BACKUP_FORCE_RESTORE),
        # The properties step already failed: that failure stays the answer,
        # with the lock's release failure behind it.
        (True, True, 503, ops.BACKUP_FORCE_RESTORE),
        # A healthy publish keeps the routine operation.
        (False, False, 500, ops.BACKUP_RESTORE),
    ],
)
def test_a_lock_release_failure_after_the_publish_keeps_the_restore_audit(
    corrupt: bool, fail_properties: bool, status: int, operation: str
) -> None:
    # The lifecycle lock is released after the post-publish steps; a release
    # that fails is still a failure after the publish, so it must
    # neither escape unaudited nor replace the step failure that preceded it.
    if corrupt:
        archive = _corrupt_fake_archive()
    else:
        archive = FakeBackupArchiveStore()
        archive.archives.add("ref")
    resp, recorder, _, _ = _force_restore_through_the_route(
        backup_store=archive,
        file_store=FakeFileStore(fail_write=fail_properties),
        storage_ref="ref",
        community_id=uuid.uuid4(),
        server_id=uuid.uuid4(),
        lifecycle_lock=_UnlockFailingLifecycleLock(),
        force=corrupt,
    )

    assert resp.status_code == status
    if fail_properties:
        assert resp.json()["reason"] == "seed_failed"
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.ERROR


def _lost_lock(*, checks_before_loss: int) -> FakeLifecycleLock:
    lock = FakeLifecycleLock()
    lock.checks_before_loss = checks_before_loss
    return lock


@pytest.mark.parametrize(
    ("checks_before_loss", "reason", "operation"),
    [
        # Lost before the store published: nothing was restored.
        (0, "lifecycle_lock_lost", ops.BACKUP_RESTORE),
        # Lost after it: the forced corrupt restore is live, the steps after it
        # were skipped, and it is audited as the force-restore it was.
        (1, "restore_incomplete", ops.BACKUP_FORCE_RESTORE),
    ],
)
def test_a_restore_that_lost_its_lifecycle_lock_is_a_503(
    checks_before_loss: int, reason: str, operation: str
) -> None:
    resp, recorder, _, _ = _force_restore_through_the_route(
        backup_store=_corrupt_fake_archive(),
        file_store=FakeFileStore(),
        storage_ref="ref",
        community_id=uuid.uuid4(),
        server_id=uuid.uuid4(),
        lifecycle_lock=_lost_lock(checks_before_loss=checks_before_loss),
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.ERROR


class _StoreDownOnDelete(FakeFileStore):
    async def delete_file(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
        rel_path: str,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        raise ServerFileStorageUnavailableError(str(server_id.value))


def test_a_store_failure_removing_a_client_only_jar_answers_restore_incomplete() -> (
    None
):
    # The last step takes a client-only row's jar out of the restored files: the
    # backup is live by then, so the answer says it was restored.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    jar = b"client-only-jar"
    plugins = FakePluginRepository()
    plugins.seed(
        ServerPlugin(
            id=PluginId.new(),
            server_id=ServerId(server_id),
            rel_path="mods/client.jar",
            filename="client.jar",
            display_name="Client",
            description=None,
            loader_type=LoaderType.MOD,
            source=PluginSource.LOCAL,
            source_project_id=None,
            source_version_id=None,
            version_number=None,
            checksum_sha512=hashlib.sha512(jar).hexdigest(),
            sha256=hashlib.sha256(jar).hexdigest(),
            size_bytes=len(jar),
            enabled=True,
            installed_by=None,
            created_at=_NOW,
            updated_at=_NOW,
            side="client",
        )
    )
    cache = FakePluginCacheStore()
    cache.blobs[hashlib.sha256(jar).hexdigest()] = jar
    file_store = _StoreDownOnDelete()
    # The fake archive store publishes nothing, so the restored jar is put here.
    file_store.files["mods/client.jar"] = jar
    archive = FakeBackupArchiveStore()
    archive.archives.add("ref")

    resp, recorder, _, _ = _force_restore_through_the_route(
        backup_store=archive,
        file_store=file_store,
        storage_ref="ref",
        community_id=community_id,
        server_id=server_id,
        plugins=plugins,
        cache=cache,
        force=False,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "restore_incomplete"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR


class _ConnectionLostAtTheClear(FakeServerRepository):
    async def set_restore_incomplete(
        self, server_id: ServerId, incomplete: bool
    ) -> None:
        if not incomplete:
            raise server_error(
                asyncpg.ConnectionDoesNotExistError(
                    "connection was closed in the middle of operation"
                ),
                invalidated=True,
            )
        await super().set_restore_incomplete(server_id, incomplete)


def test_a_database_lost_at_the_clear_answers_restore_incomplete() -> None:
    # The clear of restore_incomplete is the last step, after the publish.
    archive = FakeBackupArchiveStore()
    archive.archives.add("ref")

    resp, recorder, _, _ = _force_restore_through_the_route(
        backup_store=archive,
        file_store=FakeFileStore(),
        storage_ref="ref",
        community_id=uuid.uuid4(),
        server_id=uuid.uuid4(),
        servers=_ConnectionLostAtTheClear(),
        force=False,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "restore_incomplete"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR


@pytest.mark.parametrize("lost_at", ["clear", "lock check"])
def test_a_database_lost_after_an_unconfirmed_publish_answers_publish_unknown(
    lost_at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No read confirmed the pointer write, so the backup may not be live: a database
    # lost after it, at the clear or at the lifecycle lock's next check, does not make
    # the answer say it was restored.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        "object",
        "after_flip_unconfirmed",
        corrupt=False,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, _, _ = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
        servers=_ConnectionLostAtTheClear() if lost_at == "clear" else None,
        lifecycle_lock=(
            _lost_lock(checks_before_loss=1) if lost_at == "lock check" else None
        ),
        force=False,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "publish_unknown"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR


def test_the_restore_docstring_names_the_steps_a_store_or_database_fails() -> None:
    # The route's docstring is its OpenAPI description.
    doc = " ".join((restore_backup.__doc__ or "").split())

    assert "a failure in either is a 503" not in doc
    assert "Any other step that fails on a store or database outage" in doc
    assert "removal of a client-only jar" in doc


def _object_store_with_a_corrupt_backup(
    community_id: uuid.UUID, server_id: uuid.UUID, faults: Faults
) -> tuple[ObjectStorage, FakeS3Store, str, bytes]:
    """A real ObjectStorage over fake S3: a healthy live world, a corrupt backup."""

    backing = FakeS3Store()
    storage = ObjectStorage(faulty_s3_factory(backing, faults))
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    corrupt_region = mode_invariant_corrupt_region_bytes()

    async def _seed() -> str:
        handle = await storage.begin_snapshot(*scope)
        await storage.write_snapshot(
            handle, tar_stream({"world/region/r.0.0.mca": healthy_region_bytes()})
        )
        await storage.commit_snapshot(handle)
        key = await storage.put_backup(
            *scope, stream_of(region_targz({"world/region/r.0.0.mca": corrupt_region}))
        )
        return key.value

    return storage, backing, asyncio.run(_seed()), corrupt_region


def test_a_post_publish_cleanup_outage_still_records_the_force_restore() -> None:
    # On the object backend the restore flips the pointer, then reclaims the
    # staging and superseded prefixes. An outage in that cleanup
    # comes after the corrupt bytes are live: it is not a failed restore, so the
    # route answers 204 and audits the force-restore that published, and the
    # leftovers wait for the storage sweep.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    faults = Faults()
    storage, backing, storage_ref, corrupt_region = _object_store_with_a_corrupt_backup(
        community_id, server_id, faults
    )
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    faults.when = deletes_a_file

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.QUARANTINED
    faults.clear()

    async def _live_and_swept() -> tuple[bytes, list[str]]:
        live = await drain(storage.open_hydrate_source(*scope))
        await storage.sweep()
        return live, sorted(backing.objects)

    live, keys = asyncio.run(_live_and_swept())
    assert read_tar(live)["world/region/r.0.0.mca"] == corrupt_region
    # The sweep reclaimed what the failed cleanup left: no staging remains, and
    # only the one snapshot prefix the pointer names.
    assert not [k for k in keys if "/incoming/" in k]
    snapshots = {
        k.split("/snapshots/")[1].split("/")[0] for k in keys if "/snapshots/" in k
    }
    assert len(snapshots) == 1


def test_a_restore_spool_left_behind_still_records_the_force_restore(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The object restore removes its local archive spool last, after the flip and
    # the generation bump. A removal that fails then cannot undo
    # the publish: the route answers 204 and audits the force-restore, and the
    # leaked spool is logged.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, _, storage_ref, _ = _object_store_with_a_corrupt_backup(
        community_id, server_id, Faults()
    )
    real_unlink = Path.unlink
    leaked: list[Path] = []

    def _unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.startswith(".restore."):
            leaked.append(self)
            raise OSError(errno.EIO, "Input/output error")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _unlink)

    with caplog.at_level(logging.WARNING):
        resp, recorder, _, _ = _force_restore_through_the_route(
            backup_store=StorageBackupStoreAdapter(storage=storage),
            file_store=StorageFileStoreAdapter(storage=storage),
            storage_ref=storage_ref,
            community_id=community_id,
            server_id=server_id,
        )
    monkeypatch.undo()
    for spool in leaked:
        spool.unlink(missing_ok=True)

    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert len(leaked) == 1
    assert any(
        str(leaked[0]) in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


def test_a_spool_fault_in_an_object_restore_is_503_storage_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The local disk faults as the spooled archive is opened for extraction, so
    # after the spool was created and written: the same transient
    # 503 as a fault creating it.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, _, storage_ref, _ = _object_store_with_a_corrupt_backup(
        community_id, server_id, Faults()
    )

    def _unreadable(*_: object, **__: object) -> None:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(object_store_adapter, "_EndCheckedTar", _unreadable)

    resp, _, _, _ = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def _store_failing_its_restore(
    backend: str,
    fault: str,
    *,
    corrupt: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    unremovable: str | None = None,
) -> tuple[Storage, str]:
    """A real store over a healthy live world, whose restore of a backup fails.

    ``fault`` picks where: ``"generation"`` fails the generation
    write, before the flip; ``"after_flip"`` fails the restore once ``current``
    names the restored world (on fs the directory fsync, on object a pointer
    write whose response is lost). That fault fires once, so the steps after the
    publish meet a working store. Two object-only faults add to the lost
    response: ``"after_flip_cleanup"`` fails removing the staging, and
    ``"after_flip_unconfirmed"`` fails every read confirming the pointer. An
    fs-only one adds to the directory fsync: ``"after_flip_unreadable"`` also
    fails the restore's next read of the ``current`` link, inside the restore.
    Three more fs-only ones fail the replace of ``current`` itself, as a remote
    filesystem can: ``"replace_applied"`` applies the rename and then raises,
    ``"replace_applied_unreadable"`` also fails the next read of the link, and
    ``"replace_unapplied"`` raises without renaming, and ``"none"`` fails
    nothing. ``unremovable`` (fs only) adds a cleanup fault once ``current`` has
    changed: the first ``lstat`` of the restore's staging (``"staging"``) or of
    the snapshot the restore superseded (``"superseded"``) fails with EIO.
    """

    faults = Faults()
    storage: Storage
    if backend == "fs":
        storage = FsStorage(tmp_path)
    else:
        storage = ObjectStorage(faulty_s3_factory(FakeS3Store(), faults))
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    region = (
        mode_invariant_corrupt_region_bytes() if corrupt else healthy_region_bytes()
    )

    async def _seed() -> str:
        handle = await storage.begin_snapshot(*scope)
        await storage.write_snapshot(
            handle, tar_stream({"world/region/r.0.0.mca": healthy_region_bytes()})
        )
        await storage.commit_snapshot(handle)
        key = await storage.put_backup(
            *scope, stream_of(region_targz({"world/region/r.0.0.mca": region}))
        )
        return key.value

    storage_ref = asyncio.run(_seed())
    server_prefix = f"communities/{community_id}/servers/{server_id}/"
    server_root = tmp_path / server_prefix
    if backend == "object" and fault == "generation":
        marker = server_prefix + _GENERATION
        faults.when = lambda op, key: op == "put_object" and key == marker
    elif backend == "object":
        pointer = server_prefix + _POINTER
        unconfirmed_reads: list[str] = []

        def _lose_once(op: str, key: str) -> bool:
            if op != "put_object" or key != pointer:
                return False
            faults.lose_response = lambda op, key: False
            if fault == "after_flip_unconfirmed":
                unconfirmed_reads.extend(["head_object"] * 3)
            return True

        def _fail(op: str, key: str) -> bool:
            if fault == "after_flip_cleanup":
                return op == "delete_object" and "/incoming/" in key
            if unconfirmed_reads and key == pointer:
                unconfirmed_reads.pop()
                return True
            return False

        faults.lose_response = _lose_once
        faults.when = _fail
    elif fault == "generation":

        def _write_marker(*_: object) -> None:
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(storage, "_write_marker", _write_marker)
    else:
        link = server_root / "current"
        prior_target = os.readlink(link)
        real_fsync_dir = fs_adapter._fsync_dir

        unreadable: list[bool] = []

        def _fsync_dir(path: Path) -> None:
            if path == server_root and os.readlink(link) != prior_target:
                monkeypatch.setattr(fs_adapter, "_fsync_dir", real_fsync_dir)
                if fault == "after_flip_unreadable":
                    unreadable.append(True)
                raise OSError(errno.EIO, "Input/output error")
            real_fsync_dir(path)

        real_replace = os.replace

        def _replace(src: Any, dst: Any) -> None:
            if Path(dst) != link:
                return real_replace(src, dst)
            monkeypatch.setattr(os, "replace", real_replace)
            if fault != "replace_unapplied":
                real_replace(src, dst)
            if fault == "replace_applied_unreadable":
                unreadable.append(True)
            raise OSError(errno.EIO, "Input/output error")

        if fault.startswith("replace_"):
            monkeypatch.setattr(os, "replace", _replace)
        elif fault != "none":
            monkeypatch.setattr(fs_adapter, "_fsync_dir", _fsync_dir)
        if unremovable is not None:
            real_lstat = Path.lstat
            superseded = server_root / prior_target
            lstat_failed: list[bool] = []

            def _lstat(path: Path) -> os.stat_result:
                target = (
                    "/incoming/restore-" in str(path)
                    if unremovable == "staging"
                    else path == superseded
                )
                if target and not lstat_failed and os.readlink(link) != prior_target:
                    lstat_failed.append(True)
                    raise OSError(errno.EIO, "Input/output error")
                return real_lstat(path)

            monkeypatch.setattr(Path, "lstat", _lstat)
        if fault in ("after_flip_unreadable", "replace_applied_unreadable"):
            assert isinstance(storage, FsStorage)
            real_live_snapshot_name = storage._live_snapshot_name
            real_publish_restore = storage._publish_restore

            def _live_snapshot_name(server_root: Path) -> str | None:
                if unreadable:
                    unreadable.clear()
                    raise OSError(errno.EIO, "Input/output error")
                return real_live_snapshot_name(server_root)

            async def _publish_restore(*args: Any, **kwargs: Any) -> None:
                # The link read fails only inside the restore, so the steps
                # after it meet a working store.
                try:
                    await real_publish_restore(*args, **kwargs)
                finally:
                    unreadable.clear()

            monkeypatch.setattr(storage, "_live_snapshot_name", _live_snapshot_name)
            monkeypatch.setattr(storage, "_publish_restore", _publish_restore)
    return storage, storage_ref


# 21 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(21 * 10 + 30)
@pytest.mark.parametrize(
    ("backend", "corrupt", "operation"),
    [
        ("fs", True, ops.BACKUP_FORCE_RESTORE),
        ("object", True, ops.BACKUP_FORCE_RESTORE),
        ("fs", False, ops.BACKUP_RESTORE),
        ("object", False, ops.BACKUP_RESTORE),
    ],
)
def test_a_store_failure_after_the_restore_flip_keeps_the_restore_identity(
    backend: str,
    corrupt: bool,
    operation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The store published the backup, then its restore failed.
    # The restored world is live, so the restore finishes like any published
    # one: a forced corrupt backup is quarantined, the platform properties are
    # re-applied, the route audits the force-restore it was, and the 503 says
    # the backup was restored but did not complete.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        backend,
        "after_flip",
        corrupt=corrupt,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
        force=corrupt,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "publish_incomplete"
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.ERROR
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    expected = BackupHealth.QUARANTINED if corrupt else BackupHealth.HEALTHY
    assert persisted.health is expected
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = read_tar(asyncio.run(drain(storage.open_hydrate_source(*scope))))
    assert b"enable-rcon=" in live["server.properties"]


# 21 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(21 * 10 + 30)
@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("replace_applied", "publish_incomplete"),
        ("replace_applied_unreadable", "publish_unknown"),
    ],
)
def test_an_fs_restore_whose_replace_applied_and_raised_finishes_as_published(
    fault: str, reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The replace of ``current`` renamed and still raised, as rename(2) can on
    # NFS. One read of the link decides: it names the restored
    # snapshot, so the restore published; or it fails, so whether it published
    # is unknown. Either way the forced corrupt backup is quarantined, the
    # properties are re-applied and the force-restore is audited.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        "fs",
        fault,
        corrupt=True,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.QUARANTINED
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = read_tar(asyncio.run(drain(storage.open_hydrate_source(*scope))))
    assert b"enable-rcon=" in live["server.properties"]


# 21 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(21 * 10 + 30)
@pytest.mark.parametrize(
    ("fault", "corrupt", "reason"),
    [
        ("after_flip", True, "publish_incomplete"),
        ("replace_applied", True, "publish_incomplete"),
        ("replace_applied_unreadable", True, "publish_unknown"),
        ("after_flip", False, "publish_incomplete"),
    ],
)
def test_an_fs_restore_whose_staging_cannot_be_removed_keeps_its_outcome(
    fault: str,
    corrupt: bool,
    reason: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The fs restore failed after (or while) flipping ``current``, and removing
    # its staging then failed too: the path probe before the
    # removal can raise EIO on a failing mount. The cleanup is best-effort, so
    # the restore's own outcome still crosses the seam: the published (or
    # possibly published) backup is quarantined when corrupt, the properties
    # are re-applied, and the audit keeps the restore's identity.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        "fs",
        fault,
        corrupt=corrupt,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
        unremovable="staging",
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
        force=corrupt,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == reason
    operation = ops.BACKUP_FORCE_RESTORE if corrupt else ops.BACKUP_RESTORE
    assert [e.operation for e in recorder.events] == [operation]
    assert recorder.events[0].outcome is Outcome.ERROR
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    expected = BackupHealth.QUARANTINED if corrupt else BackupHealth.HEALTHY
    assert persisted.health is expected
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = read_tar(asyncio.run(drain(storage.open_hydrate_source(*scope))))
    assert b"enable-rcon=" in live["server.properties"]


# 22 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(22 * 10 + 30)
def test_an_fs_restore_whose_superseded_snapshot_cannot_be_removed_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fs restore published, then removing the snapshot it superseded failed.
    # That reclaim is best-effort, so the restore still succeeds:
    # 204, the force-restore audited as a success, the backup quarantined and
    # the properties re-applied. The sweep reclaims the leftover later.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        "fs",
        "none",
        corrupt=True,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
        unremovable="superseded",
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.QUARANTINED
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = read_tar(asyncio.run(drain(storage.open_hydrate_source(*scope))))
    assert b"enable-rcon=" in live["server.properties"]


# 17 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(17 * 10 + 30)
def test_an_fs_restore_whose_replace_raised_unapplied_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The replace of ``current`` raised without renaming: the read
    # of the link names the prior snapshot, so nothing was published. The
    # outage answers as one, the restore is audited as failed, the backup is
    # left as it was and the prior world stays live.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        "fs",
        "replace_unapplied",
        corrupt=True,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.HEALTHY
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = read_tar(asyncio.run(drain(storage.open_hydrate_source(*scope))))
    assert live == {"world/region/r.0.0.mca": healthy_region_bytes()}


# 21 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(21 * 10 + 30)
def test_an_fs_restore_whose_flip_cannot_be_reread_finishes_as_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fs restore flipped ``current``, then the directory fsync failed and so
    # did the next read of the ``current`` link. The flip returned,
    # so the restore published whatever a later read says: the forced corrupt
    # backup is quarantined, the properties are re-applied, the route audits the
    # force-restore, and the 503 says the restore did not complete.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        "fs",
        "after_flip_unreadable",
        corrupt=True,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "publish_incomplete"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.QUARANTINED
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = read_tar(asyncio.run(drain(storage.open_hydrate_source(*scope))))
    assert b"enable-rcon=" in live["server.properties"]


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("after_flip_cleanup", "publish_incomplete"),
        ("after_flip_unconfirmed", "publish_unknown"),
    ],
)
def test_an_object_restore_that_may_have_published_finishes_as_published(
    fault: str, reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pointer write landed and lost its response, and then the
    # staging cleanup failed, or no read could confirm the pointer. Neither may
    # turn the restore into one that published nothing: the forced corrupt
    # backup is quarantined, the platform properties are re-applied, the route
    # audits the force-restore, and the 503 says the restore did not complete.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        "object",
        fault,
        corrupt=True,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == reason
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.QUARANTINED
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = read_tar(asyncio.run(drain(storage.open_hydrate_source(*scope))))
    assert b"enable-rcon=" in live["server.properties"]


# 17 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(17 * 10 + 30)
@pytest.mark.parametrize("backend", ["fs", "object"])
def test_a_step_failing_after_a_partial_publication_is_the_answer(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The store failed after its flip and the properties re-apply then failed
    # too: the step's failure is the answer, as after any publish,
    # and the forced corrupt backup is still quarantined and audited as forced.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        backend,
        "after_flip",
        corrupt=True,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, backups, backup = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=FakeFileStore(fail_write=True),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "seed_failed"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    persisted = asyncio.run(backups.get_by_id(backup.id))
    assert persisted is not None
    assert persisted.health is BackupHealth.QUARANTINED


# 14 fsyncs on the fs backend, at 10 s each plus 30 s.
@pytest.mark.timeout(14 * 10 + 30)
@pytest.mark.parametrize("backend", ["fs", "object"])
def test_a_failed_restore_generation_write_publishes_nothing(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The generation is written before the flip, so a store
    # failure there publishes nothing: the forced corrupt backup is not live and
    # the route audits the restore that failed.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    storage, storage_ref = _store_failing_its_restore(
        backend,
        "generation",
        corrupt=True,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        community_id=community_id,
        server_id=server_id,
    )

    resp, recorder, _, _ = _force_restore_through_the_route(
        backup_store=StorageBackupStoreAdapter(storage=storage),
        file_store=StorageFileStoreAdapter(storage=storage),
        storage_ref=storage_ref,
        community_id=community_id,
        server_id=server_id,
    )
    monkeypatch.undo()

    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
    assert [e.operation for e in recorder.events] == [ops.BACKUP_RESTORE]
    assert recorder.events[0].outcome is Outcome.ERROR
    scope = (StorageCommunityId(community_id), StorageServerId(server_id))
    live = asyncio.run(drain(storage.open_hydrate_source(*scope)))
    assert read_tar(live)["world/region/r.0.0.mca"] == healthy_region_bytes()


def test_restore_with_force_query_param_passes_force_true() -> None:
    use_case = _FakeUseCase(result=RestoreResult(forced_corrupt=True, corrupt_count=2))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, restore=use_case, recorder=recorder)
    client = _client(app)
    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/restore?force=true")
    )
    # A forced corrupt restore still publishes -> 204; force was forwarded.
    assert resp.status_code == 204
    assert use_case.calls[0]["force"] is True
    # The deliberate corrupt restore records the distinct backup:force_restore
    # SUCCESS, not a routine backup:restore.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_FORCE_RESTORE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def test_delete_is_204() -> None:
    use_case = _FakeUseCase()
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, delete=use_case, recorder=recorder)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 204
    # A successful delete records backup:delete SUCCESS against the backup.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_DELETE]
    assert recorder.events[0].outcome is Outcome.SUCCESS
    assert recorder.events[0].target_type == ops.TARGET_BACKUP


def test_delete_storage_unavailable_is_503_with_reason() -> None:
    # The archive delete drives an object-store delete, so an outage there answers as it
    # does on create and restore.
    use_case = _FakeUseCase(error=BackupStorageUnavailableError("x"))
    app = _app(member=True, allow=True, delete=use_case)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_delete_unknown_backup_is_404() -> None:
    use_case = _FakeUseCase(error=BackupNotFoundError("x"))
    app = _app(member=True, allow=True, delete=use_case)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}"))
    assert resp.status_code == 404


_ARCHIVE = b"archive-bytes"


class _FakeDownload:
    """A download use case over fixed archive bytes, ranged like the real one.

    The three methods satisfy :class:`_DownloadUseCase`, checked by mypy alongside the
    real use case. The backup row is resolved once by :meth:`resolve` and carried
    (opaque here) into :meth:`archive_size` and :meth:`archive_stream`.

    A fresh stream per call (an async generator is exhausted by its first consumer, and
    one test fetches the same archive twice). ``declared`` overstates the size so a test
    can model the archive vanishing under an open stream; ``mid_stream_error`` raises
    after the first chunk for the other half of that race. ``error`` fails the size
    read.

    ``open_error`` is a delete after the size probe, in the shape the real store has:
    both backends locate the archive on the stream's FIRST iteration, so the delete
    fails there and not at the ``archive_stream`` call, which only constructs the
    stream.
    """

    def __init__(
        self,
        data: bytes = _ARCHIVE,
        *,
        chunks: list[bytes] | None = None,
        declared: int | None = None,
        error: Exception | None = None,
        open_error: Exception | None = None,
        mid_stream_error: Exception | None = None,
    ) -> None:
        self._chunks = [data] if chunks is None else chunks
        self._declared = declared
        self._error = error
        self._open_error = open_error
        self._mid_stream_error = mid_stream_error
        # Every byte_range the edge asked for, so a test can prove the range reached the
        # store rather than being sliced off a full stream.
        self.ranges: list[tuple[int, int] | None] = []

    async def resolve(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
        backup_id: BackupId,
    ) -> Backup:
        # The single row load; the backup it returns is ignored by the two methods
        # below, which read fixed bytes.
        return _backup(server_id)

    async def archive_size(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
        backup: Backup,
    ) -> int:
        if self._error is not None:
            raise self._error
        if self._declared is not None:
            return self._declared
        return sum(len(chunk) for chunk in self._chunks)

    def archive_stream(
        self,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
        backup: Backup,
        byte_range: tuple[int, int] | None = None,
    ) -> AsyncIterator[bytes]:
        self.ranges.append(byte_range)
        return self._stream(byte_range)

    async def _stream(self, byte_range: tuple[int, int] | None) -> AsyncIterator[bytes]:
        if self._open_error is not None:
            raise self._open_error
        if byte_range is None:
            for chunk in self._chunks:
                yield chunk
        else:
            first, last = byte_range
            yield b"".join(self._chunks)[first : last + 1]
        if self._mid_stream_error is not None:
            raise self._mid_stream_error


if TYPE_CHECKING:
    _real_download: _DownloadUseCase = cast(DownloadBackup, None)
    _fake_download: _DownloadUseCase = _FakeDownload()


def _bearer() -> dict[str, str]:
    return {"Authorization": f"Bearer {_tokens.issue_access_token(_user.id)}"}


def _download(
    client: TestClient, headers: dict[str, str] | None = None
) -> httpx2.Response:
    return client.get(
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/download"),
        headers=_bearer() if headers is None else headers,
    )


def test_member_without_permission_gets_403_on_download() -> None:
    app = _app(member=True, allow=False, download=_FakeDownload())
    client = _client(app)
    assert _download(client).status_code == 403


def test_download_without_credentials_is_401() -> None:
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/download"))
    assert resp.status_code == 401


def test_download_storage_unavailable_is_503_with_reason() -> None:
    # The size probe runs BEFORE any byte is on the wire, so a store outage there
    # can still choose the status: 503 storage_unavailable, not a
    # generic 500. An outage that only strikes mid-stream cannot — the status is
    # already committed — and stays a truncated body.
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=BackupStorageUnavailableError("x")),
    )
    client = _client(app)
    resp = _download(client)
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_download_streams_archive_with_disposition() -> None:
    app = _app(member=True, allow=True, download=_FakeDownload(b"archive-bytes"))
    client = _client(app)
    resp = _download(client)
    assert resp.status_code == 200
    assert resp.content == b"archive-bytes"
    assert resp.headers["content-type"] == "application/gzip"
    assert "attachment" in resp.headers["content-disposition"]
    assert ".tar.gz" in resp.headers["content-disposition"]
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
    app = _app(member=True, allow=True, download=_FakeDownload(b"archive-bytes"))
    client = _client(app)
    resp = client.request(
        "GET",
        _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/download"),
        headers={**_bearer(), **framing},
        content=iter([b"x" * 1024]),
    )
    assert resp.status_code == 413
    assert resp.json()["reason"] == "request_too_large"
    assert resp.headers["connection"] == "close"


def test_download_declares_content_length_matching_streamed_bytes() -> None:
    # The load-bearing invariant: a declared length that disagrees
    # with the streamed byte count corrupts or hangs the response over HTTP/2.
    chunks = [b"first-chunk", b"second-chunk", b"third"]
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(chunks=chunks),
        recorder=recorder,
    )
    client = _client(app)
    resp = _download(client)
    assert resp.status_code == 200
    assert resp.content == b"".join(chunks)
    assert int(resp.headers["content-length"]) == len(resp.content)
    assert resp.headers["cache-control"] == "no-store"
    # The download is still audited exactly once.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_DOWNLOAD]
    assert recorder.events[0].outcome is Outcome.SUCCESS


def test_download_aborts_when_stream_ends_short_of_declared_length() -> None:
    # A concurrent DeleteBackup (or the retention prune) can remove the archive under an
    # open stream, leaving the body short of the declared Content-Length. Counting the
    # bytes names the mismatch here, without depending on the ASGI server to notice.
    download = _FakeDownload(chunks=[b"first-chunk", b"second-chunk"], declared=1024)
    app = _app(member=True, allow=True, download=download)
    client = _client(app)
    with pytest.raises(ShortResponseBodyError):
        _download(client)


def test_download_aborts_when_archive_disappears_mid_stream() -> None:
    # The other half of the same race: the archive is removed while
    # the stream is open and the next read raises, which the store seam translates
    # to BackupNotFoundError. Headers are already on the wire, so there is no 404
    # to send — the response must abort rather than end quietly short.
    download = _FakeDownload(
        chunks=[b"first-chunk"],
        declared=1024,
        mid_stream_error=BackupNotFoundError("x"),
    )
    app = _app(member=True, allow=True, download=download)
    client = _client(app)
    with pytest.raises(BackupNotFoundError):
        _download(client)


def test_download_unknown_backup_is_404() -> None:
    app = _app(
        member=True, allow=True, download=_FakeDownload(error=BackupNotFoundError("x"))
    )
    client = _client(app)
    assert _download(client).status_code == 404


@pytest.mark.parametrize("header", [None, "bytes=0-4"])
def test_download_of_an_archive_deleted_before_the_first_read_is_404(
    header: str | None,
) -> None:
    # A delete landing after the size probe but before the body: both backends locate
    # the archive on the stream's FIRST iteration, so the delete surfaces there as the
    # store's own miss. Starlette writes the status and Content-Length before it touches
    # the body iterator, so the route begins the stream first, while a status can still
    # be chosen. The ranged path has the same window.
    recorder = RecordingAuditRecorder()
    download = _FakeDownload(open_error=BackupNotFoundError("x"), declared=1024)
    app = _app(member=True, allow=True, download=download, recorder=recorder)
    client = _client(app)
    headers = _bearer() if header is None else {**_bearer(), "Range": header}
    resp = _download(client, headers)
    assert resp.status_code == 404
    # It is the miss, not a partial: no representation was described...
    assert "content-range" not in resp.headers
    assert resp.headers["content-type"] != "application/gzip"
    # ... and nothing was recorded, exactly as for the 404s above.
    assert recorder.events == []


def test_download_storage_outage_at_the_open_is_503() -> None:
    # The open reaches the store too, before any byte is on the wire, so an outage that
    # begins after the size probe can still choose the retryable status.
    download = _FakeDownload(open_error=BackupStorageUnavailableError("x"))
    app = _app(member=True, allow=True, download=download)
    client = _client(app)
    resp = _download(client)
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


# 26 bytes, so a range's boundaries are readable in a failure message.
_RANGED = b"abcdefghijklmnopqrstuvwxyz"


def test_full_download_advertises_range_support_and_an_etag() -> None:
    # Without Accept-Ranges a browser will not even attempt a ranged resume, and
    # without an ETag it cannot validate that the bytes it resumes into are the
    # same representation.
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    resp = _download(client)
    assert resp.status_code == 200
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.headers["etag"].startswith('"')


def test_the_etag_covers_the_archive_size() -> None:
    # The archive is immutable per backup id, so the id plus its byte count
    # identifies the exact bytes: two archives of different length under the
    # same id could never share a validator.
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    path = _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/download")
    first = client.get(path, headers=_bearer())
    same = client.get(path, headers=_bearer())
    assert first.headers["etag"] == same.headers["etag"]

    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED + b"!"))
    other = _client(app).get(path, headers=_bearer())
    assert other.headers["etag"] != first.headers["etag"]


def test_open_ended_range_resumes_from_the_offset() -> None:
    download = _FakeDownload(_RANGED)
    app = _app(member=True, allow=True, download=download)
    client = _client(app)
    resp = _download(client, {**_bearer(), "Range": "bytes=20-"})
    assert resp.status_code == 206
    assert resp.content == _RANGED[20:]
    assert resp.headers["content-range"] == "bytes 20-25/26"
    assert int(resp.headers["content-length"]) == 6
    assert resp.headers["accept-ranges"] == "bytes"
    # The store was asked for exactly those bytes, not the whole archive.
    assert download.ranges == [(20, 25)]


def test_closed_range_serves_exactly_that_span() -> None:
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    resp = _download(client, {**_bearer(), "Range": "bytes=5-9"})
    assert resp.status_code == 206
    assert resp.content == b"fghij"
    assert resp.headers["content-range"] == "bytes 5-9/26"
    assert int(resp.headers["content-length"]) == 5


def test_suffix_range_serves_the_final_bytes() -> None:
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    resp = _download(client, {**_bearer(), "Range": "bytes=-3"})
    assert resp.status_code == 206
    assert resp.content == b"xyz"
    assert resp.headers["content-range"] == "bytes 23-25/26"


@pytest.mark.parametrize(
    ("header", "expected", "content_range"),
    [
        ("bytes=0-0", b"a", "bytes 0-0/26"),
        ("bytes=25-25", b"z", "bytes 25-25/26"),
        ("bytes=0-25", _RANGED, "bytes 0-25/26"),
        ("bytes=1-25", _RANGED[1:], "bytes 1-25/26"),
        ("bytes=0-99", _RANGED, "bytes 0-25/26"),
    ],
)
def test_range_boundaries(header: str, expected: bytes, content_range: str) -> None:
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    resp = _download(client, {**_bearer(), "Range": header})
    assert resp.status_code == 206
    assert resp.content == expected
    assert resp.headers["content-range"] == content_range
    assert int(resp.headers["content-length"]) == len(expected)


def test_unsatisfiable_range_is_416_naming_the_size() -> None:
    recorder = RecordingAuditRecorder()
    download = _FakeDownload(_RANGED)
    app = _app(member=True, allow=True, download=download, recorder=recorder)
    client = _client(app)
    resp = _download(client, {**_bearer(), "Range": "bytes=26-"})
    assert resp.status_code == 416
    assert resp.headers["content-range"] == "bytes */26"
    assert resp.json()["reason"] == "range_not_satisfiable"
    # No stream is opened for a range that cannot be served...
    assert download.ranges == []
    # ... so nothing is recorded either — as for a 404.
    assert recorder.events == []


@pytest.mark.parametrize(
    "header",
    ["bytes=abc", "items=0-25", "bytes=10-5", "bytes=0-4,10-14"],
)
def test_unusable_range_serves_the_whole_archive(header: str) -> None:
    # A malformed or multi-range request is answered as if Range were absent.
    download = _FakeDownload(_RANGED)
    app = _app(member=True, allow=True, download=download)
    client = _client(app)
    resp = _download(client, {**_bearer(), "Range": header})
    assert resp.status_code == 200
    assert resp.content == _RANGED
    assert download.ranges == [None]


def test_partial_download_is_audited_like_a_full_one() -> None:
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True, allow=True, download=_FakeDownload(_RANGED), recorder=recorder
    )
    client = _client(app)
    resp = _download(client, {**_bearer(), "Range": "bytes=10-"})
    assert resp.status_code == 206
    assert [e.operation for e in recorder.events] == [ops.BACKUP_DOWNLOAD]
    assert recorder.events[0].outcome is Outcome.SUCCESS


def test_partial_download_aborts_when_the_range_ends_short() -> None:
    # The declared length of a 206 is the range's length, and the same short-body guard
    # applies to it: the store returning fewer bytes than the range promised fails the
    # response here.
    download = _FakeDownload(chunks=[b"short"], declared=1024)
    app = _app(member=True, allow=True, download=download)
    client = _client(app)
    with pytest.raises(ShortResponseBodyError):
        _download(client, {**_bearer(), "Range": "bytes=0-99"})


def test_if_range_matching_the_etag_applies_the_range() -> None:
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    path = _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/download")
    etag = client.get(path, headers=_bearer()).headers["etag"]

    resp = client.get(
        path, headers={**_bearer(), "Range": "bytes=20-", "If-Range": etag}
    )
    assert resp.status_code == 206
    assert resp.content == _RANGED[20:]


def test_if_range_not_matching_serves_the_whole_archive() -> None:
    # The representation the client started from is gone, so resuming into it
    # would splice two different archives: send the current one whole instead.
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    resp = _download(
        client, headers={**_bearer(), "Range": "bytes=20-", "If-Range": '"stale"'}
    )
    assert resp.status_code == 200
    assert resp.content == _RANGED


def test_if_range_carrying_the_weak_form_of_our_etag_serves_the_whole_archive() -> None:
    # If-Range is compared with the STRONG function (RFC 9110 Section 13.1.5), so
    # ``W/`` in front of our own tag is deliberately not a match.
    app = _app(member=True, allow=True, download=_FakeDownload(_RANGED))
    client = _client(app)
    path = _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/download")
    etag = client.get(path, headers=_bearer()).headers["etag"]

    resp = client.get(
        path, headers={**_bearer(), "Range": "bytes=20-", "If-Range": f"W/{etag}"}
    )
    assert resp.status_code == 200
    assert resp.content == _RANGED


def test_if_range_without_a_range_is_a_plain_full_download() -> None:
    # If-Range only ever gates a Range; on its own it decides nothing, whether or
    # not it matches.
    download = _FakeDownload(_RANGED)
    app = _app(member=True, allow=True, download=download)
    client = _client(app)
    path = _url(uuid.uuid4(), uuid.uuid4(), f"/{uuid.uuid4()}/download")
    etag = client.get(path, headers=_bearer()).headers["etag"]

    matching = client.get(path, headers={**_bearer(), "If-Range": etag})
    stale = client.get(path, headers={**_bearer(), "If-Range": '"stale"'})

    assert matching.status_code == 200
    assert matching.content == _RANGED
    assert stale.status_code == 200
    assert stale.content == _RANGED
    assert download.ranges == [None, None, None]


def _grant_url(
    community: uuid.UUID, server: uuid.UUID, backup: uuid.UUID, *, subject: User
) -> str:
    """The download URL a grant minted for this triple would produce."""

    issued = _tokens.issue_download_grant(
        subject.id, download_grant_resource(community, server, backup)
    )
    return _url(community, server, f"/{backup}/download?grant={issued.token}")


def _mint(
    client: TestClient, community: uuid.UUID, server: uuid.UUID, backup: uuid.UUID
) -> httpx2.Response:
    return client.post(
        _url(community, server, f"/{backup}/download-grant"), headers=_bearer()
    )


def test_non_member_gets_404_on_download_grant() -> None:
    app = _app(member=False, allow=True, download=_FakeDownload())
    client = _client(app)
    resp = _mint(client, uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_download_grant() -> None:
    app = _app(member=True, allow=False, download=_FakeDownload())
    client = _client(app)
    resp = _mint(client, uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("unknown_backup", (404, "not_found")),
        ("archive_missing", (404, "not_found")),
        ("store_unavailable", (503, "storage_unavailable")),
    ],
)
def test_download_grant_answers_what_the_download_would(
    case: str, expected: tuple[int, str]
) -> None:
    """The mint runs the download's own pre-flight, the row lookup and then the
    archive's size, so a backup the download would refuse gets that refusal and no
    grant. A grant for it would have the browser save the download's problem+json under
    the archive's filename."""

    community, server = uuid.uuid4(), uuid.uuid4()
    servers = FakeServerRepository()
    servers.seed(_stopped_server(community, server))
    backups = FakeBackupRepository()
    backup = _backup_row(server, "ref")
    if case != "unknown_backup":
        backups.seed(backup)
    # Holds no archive under "ref".
    store = FakeBackupArchiveStore()
    if case == "store_unavailable":
        store.unavailable_refs.add("ref")
    download = DownloadBackup(
        uow=ServersFakeUnitOfWork(servers=servers, backups=backups),
        backup_store=store,
    )
    client = _client(_app(member=True, allow=True, download=download))

    minted = _mint(client, community, server, backup.id.value)
    downloaded = client.get(
        _url(community, server, f"/{backup.id.value}/download"), headers=_bearer()
    )

    assert (minted.status_code, minted.json()["reason"]) == expected
    assert (downloaded.status_code, downloaded.json()["reason"]) == expected


def test_download_grant_response_is_not_cached_and_reports_expiry() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    resp = _mint(client, community, server, backup)
    assert resp.status_code == 200
    # A URL that carries a credential must never sit in a shared cache.
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["download_url"].startswith(
        f"/api/communities/{community}/servers/{server}/backups/{backup}/download?grant="
    )
    assert body["expires_at"] == (
        _NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS)
    ).isoformat().replace("+00:00", "Z")


def test_minting_a_grant_records_no_audit_event() -> None:
    # Bytes leave the system at redemption, not at issuance.
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, download=_FakeDownload(), recorder=recorder)
    client = _client(app)
    assert _mint(client, uuid.uuid4(), uuid.uuid4(), uuid.uuid4()).status_code == 200
    assert recorder.events == []


def test_minted_url_downloads_without_an_authorization_header() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    download = _FakeDownload(_ARCHIVE)
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True,
        allow=True,
        download=download,
        recorder=recorder,
    )
    client = _client(app)
    url = _mint(client, community, server, backup).json()["download_url"]

    resp = client.get(url)

    assert resp.status_code == 200
    assert resp.content == _ARCHIVE
    assert resp.headers["content-type"] == "application/gzip"
    assert int(resp.headers["content-length"]) == len(_ARCHIVE)
    assert resp.headers["cache-control"] == "no-store"
    assert ".tar.gz" in resp.headers["content-disposition"]
    # Exactly one audit row, at redemption, with the grant's subject as actor.
    assert [e.operation for e in recorder.events] == [ops.BACKUP_DOWNLOAD]
    assert recorder.events[0].actor_id == _user.id.value


def test_grant_redeemed_download_matches_the_bearer_response() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(_ARCHIVE),
    )
    client = _client(app)
    path = _url(community, server, f"/{backup}/download")

    with_bearer = client.get(path, headers=_bearer())
    with_grant = client.get(_grant_url(community, server, backup, subject=_user))

    assert with_grant.status_code == with_bearer.status_code == 200
    assert with_grant.content == with_bearer.content
    for header in ("content-type", "content-length", "content-disposition"):
        assert with_grant.headers[header] == with_bearer.headers[header]
    assert with_grant.headers["cache-control"] == with_bearer.headers["cache-control"]


def test_grant_is_rejected_after_its_ttl() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    url = _grant_url(community, server, backup, subject=_user)

    _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))

    assert client.get(url).status_code == 401


def test_grant_is_rejected_on_another_backup() -> None:
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, download_grant_resource(community, server, uuid.uuid4())
    )
    other = uuid.uuid4()

    resp = client.get(
        _url(community, server, f"/{other}/download?grant={issued.token}")
    )

    assert resp.status_code == 401


def test_grant_is_rejected_under_another_server_or_community() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, download_grant_resource(community, server, backup)
    )

    other_server = client.get(
        _url(community, uuid.uuid4(), f"/{backup}/download?grant={issued.token}")
    )
    other_community = client.get(
        _url(uuid.uuid4(), server, f"/{backup}/download?grant={issued.token}")
    )

    assert other_server.status_code == 401
    assert other_community.status_code == 401


def test_grant_is_not_accepted_as_a_bearer_token() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, download_grant_resource(community, server, backup)
    )

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers={"Authorization": f"Bearer {issued.token}"},
    )

    assert resp.status_code == 401


def test_access_token_is_not_accepted_as_a_grant() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    access = _tokens.issue_access_token(_user.id)

    resp = client.get(_url(community, server, f"/{backup}/download?grant={access}"))

    assert resp.status_code == 401


def test_grant_loses_to_a_permission_revoked_after_issuance() -> None:
    # The grant proves identity, never authority: authorization is decided afresh.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=False, download=_FakeDownload())
    client = _client(app)

    resp = client.get(_grant_url(community, server, backup, subject=_user))

    assert resp.status_code == 403


def test_grant_loses_to_a_membership_removed_after_issuance() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=False, allow=True, download=_FakeDownload())
    client = _client(app)

    resp = client.get(_grant_url(community, server, backup, subject=_user))

    assert resp.status_code == 404


def test_grant_for_a_deactivated_subject_is_rejected() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        subject=make_user(active=False),
        download=_FakeDownload(),
    )
    client = _client(app)

    resp = client.get(_grant_url(community, server, backup, subject=_user))

    assert resp.status_code == 401


# A grant lives 30 s but a multi-GB transfer does not. Redeeming a grant also mints an
# httpOnly cookie carrying the same resource-scoped authority for longer, and the
# browser's retry of an interrupted download authenticates with that.


def _set_cookie_header(resp: httpx2.Response) -> str:
    # The TestClient runs over plain HTTP, so a Secure cookie is never stored in
    # the jar; inspect the raw Set-Cookie header instead.
    headers: list[str] = resp.headers.get_list("set-cookie")
    for header in headers:
        if header.startswith(f"{DOWNLOAD_COOKIE_NAME}="):
            return header
    raise AssertionError(f"no download cookie in {headers!r}")


def _assert_no_download_cookie(resp: httpx2.Response) -> None:
    headers: list[str] = resp.headers.get_list("set-cookie")
    assert not any(h.startswith(f"{DOWNLOAD_COOKIE_NAME}=") for h in headers), (
        f"unexpected download cookie in {headers!r}"
    )


def _cookie_header(
    community: uuid.UUID,
    server: uuid.UUID,
    backup: uuid.UUID,
    *,
    subject: User | None = None,
) -> dict[str, str]:
    """The Cookie header a browser holding this triple's download cookie sends."""

    value = _tokens.issue_download_cookie(
        (subject if subject is not None else _user).id,
        download_grant_resource(community, server, backup),
    )
    return {"Cookie": f"{DOWNLOAD_COOKIE_NAME}={value}"}


def test_grant_redemption_sets_a_path_scoped_httponly_cookie() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    client = _client(app)

    resp = client.get(_grant_url(community, server, backup, subject=_user))

    assert resp.status_code == 200
    cookie = _set_cookie_header(resp)
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    # Starlette renders the SameSite value lowercase.
    assert "SameSite=strict" in cookie
    # Scoped to this one download's own URL path: the browser attaches it to no
    # other route, this server's other backups included.
    assert (
        f"Path=/api/communities/{community}/servers/{server}"
        f"/backups/{backup}/download" in cookie
    )
    assert f"Max-Age={_COOKIE_TTL_SECONDS}" in cookie


def test_a_bearer_download_sets_no_cookie() -> None:
    # A non-browser client never asked for one, and it already carries a credential that
    # outlives the grant.
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    client = _client(app)

    resp = _download(client)

    assert resp.status_code == 200
    _assert_no_download_cookie(resp)


def test_expired_grant_download_is_retried_with_the_cookie() -> None:
    # The whole point: the URL the browser retries still carries the grant it was
    # given, which has expired by then.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    client = _client(app)
    url = _grant_url(community, server, backup, subject=_user)
    cookie = _cookie_header(community, server, backup)

    _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))

    assert client.get(url).status_code == 401
    resumed = client.get(url, headers=cookie)
    assert resumed.status_code == 200
    assert resumed.content == _ARCHIVE


def test_expired_grant_ranged_retry_is_served_a_206_with_the_cookie() -> None:
    # The retry a resume actually issues: a Range request, which the cookie has to
    # authenticate exactly like a full one.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    client = _client(app)
    url = _grant_url(community, server, backup, subject=_user)
    headers = _cookie_header(community, server, backup) | {"Range": "bytes=5-"}

    _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))
    resp = client.get(url, headers=headers)

    assert resp.status_code == 206
    assert resp.content == _ARCHIVE[5:]
    assert (
        resp.headers["content-range"] == f"bytes 5-{len(_ARCHIVE) - 1}/{len(_ARCHIVE)}"
    )


def test_cookie_alone_downloads_without_any_grant_in_the_url() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    client = _client(app)

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers=_cookie_header(community, server, backup),
    )

    assert resp.status_code == 200
    assert resp.content == _ARCHIVE


def test_cookie_is_rejected_after_its_own_ttl() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    headers = _cookie_header(community, server, backup)

    _clock.set(_NOW + dt.timedelta(seconds=_COOKIE_TTL_SECONDS))

    resp = client.get(_url(community, server, f"/{backup}/download"), headers=headers)
    assert resp.status_code == 401


def test_cookie_is_rejected_on_another_backup() -> None:
    # The Path scope narrows what the browser sends; the signed resource claim is
    # what decides. A cookie replayed onto a sibling resource opens nothing.
    community, server = uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    headers = _cookie_header(community, server, uuid.uuid4())

    resp = client.get(
        _url(community, server, f"/{uuid.uuid4()}/download"), headers=headers
    )

    assert resp.status_code == 401


def test_cookie_is_rejected_under_another_server_or_community() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    headers = _cookie_header(community, server, backup)

    other_server = client.get(
        _url(community, uuid.uuid4(), f"/{backup}/download"), headers=headers
    )
    other_community = client.get(
        _url(uuid.uuid4(), server, f"/{backup}/download"), headers=headers
    )

    assert other_server.status_code == 401
    assert other_community.status_code == 401


def test_cookie_is_not_accepted_in_the_query_string() -> None:
    # The separation that keeps the longer-lived credential out of access logs,
    # browser history and any Referer.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    value = _tokens.issue_download_cookie(
        _user.id, download_grant_resource(community, server, backup)
    )

    resp = client.get(_url(community, server, f"/{backup}/download?grant={value}"))

    assert resp.status_code == 401


def test_grant_is_not_accepted_as_the_cookie() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    issued = _tokens.issue_download_grant(
        _user.id, download_grant_resource(community, server, backup)
    )

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers={"Cookie": f"{DOWNLOAD_COOKIE_NAME}={issued.token}"},
    )

    assert resp.status_code == 401


def test_cookie_is_not_accepted_as_a_bearer_token() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    value = _tokens.issue_download_cookie(
        _user.id, download_grant_resource(community, server, backup)
    )

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers={"Authorization": f"Bearer {value}"},
    )

    assert resp.status_code == 401


def test_cookie_does_not_rescue_a_rejected_bearer_token() -> None:
    # The header still wins outright: the cookie is a fallback transport for a
    # browser, never a way around a session token the server refused.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    headers = _cookie_header(community, server, backup) | {
        "Authorization": "Bearer not-a-token"
    }

    resp = client.get(_url(community, server, f"/{backup}/download"), headers=headers)

    assert resp.status_code == 401


def test_a_cookie_authenticated_download_does_not_renew_the_cookie() -> None:
    # No sliding window: a cookie's life is bounded by the redemption that minted
    # it, so repeated retries cannot extend it indefinitely.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    client = _client(app)

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers=_cookie_header(community, server, backup),
    )

    assert resp.status_code == 200
    _assert_no_download_cookie(resp)


def test_a_cookie_authenticated_download_acts_as_the_cookies_subject() -> None:
    # The cookie is the identity: the bytes leave attributed to whoever it names,
    # not to whatever subject some other channel would have resolved.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    recorder = RecordingAuditRecorder()
    app = _app(
        member=True, allow=True, download=_FakeDownload(_ARCHIVE), recorder=recorder
    )
    client = _client(app)

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers=_cookie_header(community, server, backup),
    )

    assert resp.status_code == 200
    assert [e.operation for e in recorder.events] == [ops.BACKUP_DOWNLOAD]
    assert recorder.events[0].actor_id == _user.id.value


def test_a_cookie_naming_an_unknown_user_is_rejected() -> None:
    # Nothing but the signature vouches for the ``sub`` claim, so the row is loaded:
    # a cookie for a user this deployment does not have opens nothing.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers=_cookie_header(
            community,
            server,
            backup,
            subject=make_user(),  # never seeded
        ),
    )

    assert resp.status_code == 401


def test_cookie_loses_to_a_permission_revoked_after_the_mint() -> None:
    # Identity, never authority — the same posture the grant has.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=False, download=_FakeDownload())
    client = _client(app)

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers=_cookie_header(community, server, backup),
    )

    assert resp.status_code == 403


def test_cookie_for_a_deactivated_subject_is_rejected() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        subject=make_user(active=False),
        download=_FakeDownload(),
    )
    client = _client(app)

    resp = client.get(
        _url(community, server, f"/{backup}/download"),
        headers=_cookie_header(community, server, backup),
    )

    assert resp.status_code == 401


def test_a_grant_redemption_that_fails_the_gate_mints_no_cookie() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=False, download=_FakeDownload())
    client = _client(app)

    resp = client.get(_grant_url(community, server, backup, subject=_user))

    assert resp.status_code == 403
    _assert_no_download_cookie(resp)


def test_a_grant_redemption_that_404s_mints_no_cookie() -> None:
    # The gate passed but the archive is gone: no credential for bytes never served.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(
        member=True,
        allow=True,
        download=_FakeDownload(error=BackupNotFoundError("x")),
    )
    client = _client(app)

    resp = client.get(_grant_url(community, server, backup, subject=_user))

    assert resp.status_code == 404
    _assert_no_download_cookie(resp)


def test_the_browser_jar_carries_the_cookie_back_to_the_retry() -> None:
    """End to end through a real cookie jar, over https so Secure applies.

    The attribute assertions above cannot show that the Path and Secure scoping
    actually let a client resend the cookie — a mistake in either fails silently,
    as a download that simply stops resuming.
    """

    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    url = _grant_url(community, server, backup, subject=_user)
    with TestClient(app, base_url="https://testserver") as client:  # type: ignore[arg-type]
        assert client.get(url).status_code == 200
        # The grant in the URL has expired; only the jar's cookie is left.
        _clock.set(_NOW + dt.timedelta(seconds=_GRANT_TTL_SECONDS))
        assert client.get(url).status_code == 200
        # ...and it is scoped to this download alone.
        other = _url(community, server, f"/{uuid.uuid4()}/download")
        assert client.get(other).status_code == 401


def test_a_download_with_no_credential_at_all_is_401_before_the_path_is_parsed() -> (
    None
):
    # Reading the cookie must not pull the resource composition ahead of the
    # no-credential 401: composing it parses the path ids, which would turn this into a
    # 422.
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)

    resp = client.get(
        f"/api/communities/notauuid/servers/{uuid.uuid4()}"
        f"/backups/{uuid.uuid4()}/download"
    )

    assert resp.status_code == 401


def test_cookie_omits_secure_when_configured_for_plain_http() -> None:
    # The localhost-dev knob: with Secure set the browser stores nothing over plain
    # HTTP, and every resume after the grant expires is a 401.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(_ARCHIVE))
    # Enter the client first: its lifespan startup stores app.state.settings.
    client = _client(app)
    settings = _shared_app.state.settings
    insecure = settings.model_copy(
        update={
            "auth": settings.auth.model_copy(
                update={
                    "token": settings.auth.token.model_copy(
                        update={"download_cookie_secure": False}
                    )
                }
            )
        }
    )
    _shared_app.dependency_overrides[get_settings] = lambda: insecure

    resp = client.get(_grant_url(community, server, backup, subject=_user))

    assert resp.status_code == 200
    cookie = _set_cookie_header(resp)
    assert "Secure" not in cookie
    assert "HttpOnly" in cookie


def test_backup_download_declares_no_store_under_every_credential() -> None:
    # The header belongs to the response being a per-user body, not to the
    # credential that fetched it, and a partial response carries the same bytes
    # as the whole one. A cookie-authenticated request in particular carries no
    # Authorization, so RFC 9111 Section 3.5's default protection from shared
    # caches does not cover it.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)
    url = _url(community, server, f"/{backup}/download")
    cookie = _cookie_header(community, server, backup)
    # Last, because redeeming a grant mints the cookie into the client's jar.
    grant_url = _grant_url(community, server, backup, subject=_user)

    responses = [
        client.get(url, headers=_bearer()),
        client.get(url, headers={**_bearer(), "Range": "bytes=0-3"}),
        client.get(url, headers=cookie),
        client.get(url, headers={**cookie, "Range": "bytes=0-3"}),
        client.get(grant_url),
        client.get(grant_url, headers={"Range": "bytes=0-3"}),
    ]

    assert [r.status_code for r in responses] == [200, 206, 200, 206, 200, 206]
    for resp in responses:
        assert resp.headers["cache-control"] == "no-store"


# A resumable-download client asks HEAD first, to learn the size and whether
# Accept-Ranges is offered, before deciding to issue a ranged GET. Tested per route and
# per credential.

# The headers a probe exists to learn, all of which the GET declares.
_PROBE_HEADERS = (
    "content-type",
    "content-length",
    "content-disposition",
    "cache-control",
    "accept-ranges",
    "etag",
)


def test_backup_head_answers_the_gets_headers_under_every_credential() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(b"archive-bytes"))
    client = _client(app)
    url = _url(community, server, f"/{backup}/download")
    cookie = _cookie_header(community, server, backup)
    # Last, because redeeming a grant mints the cookie into the client's jar.
    grant_url = _grant_url(community, server, backup, subject=_user)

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
        for name in _PROBE_HEADERS:
            assert resp.headers[name] == served.headers[name], name


def test_backup_head_neither_opens_the_archive_nor_records_a_download() -> None:
    # Opening the stream is what makes the store locate the archive, and on the
    # filesystem backend hold a descriptor to it, for a caller that asked for no bytes.
    #
    # A probe is not a download either, so it records nothing: an audited HEAD
    # would inflate the backup:download count.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    download = _FakeDownload(b"archive-bytes")
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, download=download, recorder=recorder)
    client = _client(app)

    resp = client.head(
        _url(community, server, f"/{backup}/download"), headers=_bearer()
    )

    assert resp.status_code == 200
    # ``ranges`` is appended to by archive_stream, so an empty list is the stream
    # never having been opened.
    assert download.ranges == []
    assert recorder.events == []


def test_backup_head_ignores_range_and_reports_the_whole_archive() -> None:
    # RFC 9110 Section 14.2: a server MUST ignore Range on a method for which
    # range handling is not defined, and GET is the only such method. So a probe
    # that carries a Range still learns the size of the whole archive — including
    # a range the GET would answer 416 for.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload(b"archive-bytes"))
    client = _client(app)
    url = _url(community, server, f"/{backup}/download")

    partial = client.head(url, headers={**_bearer(), "Range": "bytes=0-3"})
    unsatisfiable = client.head(url, headers={**_bearer(), "Range": "bytes=9999-"})

    for resp in (partial, unsatisfiable):
        assert resp.status_code == 200
        assert "content-range" not in resp.headers
        assert int(resp.headers["content-length"]) == len(b"archive-bytes")


def _credential(
    kind: str, community: uuid.UUID, server: uuid.UUID, backup: uuid.UUID
) -> tuple[str, dict[str, str]]:
    """The download URL and headers for one of the three credential transports."""

    url = _url(community, server, f"/{backup}/download")
    if kind == "bearer":
        return url, _bearer()
    if kind == "cookie":
        return url, _cookie_header(community, server, backup)
    return _grant_url(community, server, backup, subject=_user), {}


@pytest.mark.parametrize("kind", ["bearer", "cookie", "grant"])
@pytest.mark.parametrize(
    ("member", "allow", "error", "expected"),
    [
        (True, True, None, 200),
        (False, True, None, 404),
        (True, False, None, 403),
        (True, True, BackupNotFoundError("x"), 404),
        (True, True, BackupStorageUnavailableError("x"), 503),
    ],
)
def test_backup_head_is_answered_exactly_like_the_get(
    kind: str, member: bool, allow: bool, error: Exception | None, expected: int
) -> None:
    # A HEAD that skipped or weakened a check would be a security defect: every
    # credential is refused on the probe exactly where it is refused on the download.
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=member, allow=allow, download=_FakeDownload(error=error))
    url, headers = _credential(kind, community, server, backup)

    probed = _client(app).head(url, headers=headers)
    served = _client(app).get(url, headers=headers)

    assert probed.status_code == served.status_code == expected


def test_backup_head_without_credentials_is_401() -> None:
    community, server, backup = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    app = _app(member=True, allow=True, download=_FakeDownload())
    client = _client(app)

    resp = client.head(_url(community, server, f"/{backup}/download"))

    assert resp.status_code == 401


def _multipart() -> dict[str, tuple[str, bytes, str]]:
    return {"file": ("backup.tar.gz", b"\x1f\x8bcontent", "application/gzip")}


def test_member_without_permission_gets_403_on_upload() -> None:
    app = _app(member=True, allow=False, upload=_FakeUseCase())
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart())
    assert resp.status_code == 403


class _ReadingUpload(_FakeUseCase):
    """An upload use case that records the bytes of the part it is handed.

    The part is the request's spool, which the request closes as it ends.
    """

    async def __call__(self, **kwargs: object) -> object:
        content = cast(BinaryIO, kwargs["content"])
        content.seek(0)
        return await super().__call__(**{**kwargs, "content": content.read()})


def test_upload_returns_201_and_passes_actor() -> None:
    server = ServerId(uuid.uuid4())
    use_case = _ReadingUpload(
        result=Backup(
            id=BackupId(uuid.uuid4()),
            server_id=server,
            storage_ref="ref",
            size_bytes=9,
            source=BackupSource.UPLOADED,
            health=BackupHealth.UNKNOWN,
            created_by=uuid.uuid4(),
            created_at=_NOW,
        )
    )
    app = _app(member=True, allow=True, upload=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), server.value, "/upload"), files=_multipart())
    assert resp.status_code == 201
    assert resp.json()["source"] == "uploaded"
    assert resp.json()["health"] == "unknown"
    assert isinstance(use_case.calls[0]["created_by"], uuid.UUID)
    assert use_case.calls[0]["content"] == b"\x1f\x8bcontent"


def test_upload_invalid_archive_is_422() -> None:
    use_case = _FakeUseCase(error=InvalidBackupArchiveError("bad"))
    app = _app(member=True, allow=True, upload=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart())
    assert resp.status_code == 422


def test_upload_member_under_root_properties_is_422_platform_managed_path() -> None:
    # A member that would stand a DIRECTORY at the root ``server.properties`` path on
    # restore gets the same reason the files-API doors give, not the generic
    # ``invalid_archive`` a non-tar body gets.
    use_case = _FakeUseCase(
        error=InvalidFilePathError(
            "server.properties/notes.txt", reason="platform_managed_path"
        )
    )
    app = _app(member=True, allow=True, upload=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart())
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_path"


def test_upload_too_large_is_413() -> None:
    use_case = _FakeUseCase(error=FileTooLargeError("big"))
    app = _app(member=True, allow=True, upload=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart())
    assert resp.status_code == 413


def test_upload_storage_unavailable_is_503_with_reason() -> None:
    # The validated archive could not be written to the store.
    use_case = _FakeUseCase(error=BackupStorageUnavailableError("x"))
    app = _app(member=True, allow=True, upload=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart())
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


# A refusal on an upload route leaves one INFO line naming the route and the reason, and
# nothing the request carried: the sentinel rides in the filename, the query string and,
# for the 422, a member name the problem's ``detail`` echoes.

_SENTINEL = "sentinel-7c1f"
_UPLOAD_TEMPLATE = "/communities/{community_id}/servers/{server_id}/backups/upload"


@pytest.mark.parametrize(
    ("credentialled", "body", "status_code", "reason"),
    [
        pytest.param(False, b"x", 401, "invalid_token", id="no-credential"),
        pytest.param(
            False,
            b"x" * (ANONYMOUS_MAX_REQUEST_BODY_BYTES + 1),
            413,
            ANONYMOUS_REASON,
            id="body-past-the-anonymous-limit",
        ),
        pytest.param(True, b"x", 422, "invalid_archive", id="invalid-archive"),
    ],
)
def test_an_upload_refusal_leaves_one_log_line_without_the_request(
    caplog: pytest.LogCaptureFixture,
    body_credential: dict[str, str],
    credentialled: bool,
    body: bytes,
    status_code: int,
    reason: str,
) -> None:
    use_case = _FakeUseCase(
        error=InvalidBackupArchiveError(f"unsafe member: '{_SENTINEL}' is a symlink")
    )
    app = cast(FastAPI, _app(member=True, allow=True, upload=use_case))
    if not credentialled:
        # The route's own authentication answers, as it does for a real caller.
        del app.dependency_overrides[get_current_user]
    client = _client(app)
    caplog.set_level(logging.INFO, logger=http_body_limit.__name__)

    resp = client.post(
        _url(uuid.uuid4(), uuid.uuid4(), f"/upload?{_SENTINEL}=1"),
        files={"file": (f"{_SENTINEL}.tar.gz", body, "application/gzip")},
        headers=body_credential if credentialled else {},
    )

    assert resp.status_code == status_code
    assert resp.json()["reason"] == reason
    [record] = [r for r in caplog.records if r.name == http_body_limit.__name__]
    assert record.levelno == logging.INFO
    assert record.getMessage() == (
        f"upload refused: POST {_UPLOAD_TEMPLATE} answered {status_code} {reason}"
    )
    assert _SENTINEL not in repr(vars(record))


# The backup upload and the files extract validate on one small pool, so they
# admit only a few archive uploads at a time between them and refuse the rest
# at once, before the archive is read.


def _uploaded_backup() -> Backup:
    return Backup(
        id=BackupId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        storage_ref="ref",
        size_bytes=9,
        source=BackupSource.UPLOADED,
        health=BackupHealth.UNKNOWN,
        created_by=uuid.uuid4(),
        created_at=_NOW,
    )


def _with_admission(app: object, admission: ArchiveUploadAdmission) -> None:
    cast(FastAPI, app).dependency_overrides[get_archive_upload_admission] = lambda: (
        admission
    )


def test_upload_while_every_admission_slot_is_held_is_503_upload_busy() -> None:
    use_case = _FakeUseCase(result=_uploaded_backup())
    admission = ArchiveUploadAdmission(limit=1)
    app = _app(member=True, allow=True, upload=use_case)
    _with_admission(app, admission)
    client = _client(app)

    with admission.slot():
        resp = client.post(
            _url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart()
        )

    assert resp.status_code == 503
    assert resp.json()["reason"] == "upload_busy"
    # Nothing knows when a slot frees, so no number is invented.
    assert "Retry-After" not in resp.headers
    assert use_case.calls == []


class _SlotProbingUpload(_FakeUseCase):
    """An upload use case that records whether its request still holds a slot."""

    def __init__(
        self, admission: ArchiveUploadAdmission, *, error: Exception | None = None
    ) -> None:
        super().__init__(result=_uploaded_backup(), error=error)
        self._admission = admission
        self.held_a_slot: list[bool] = []

    async def __call__(self, **kwargs: object) -> object:
        try:
            with self._admission.slot():
                self.held_a_slot.append(False)
        except UploadBusyError:
            self.held_a_slot.append(True)
        return await super().__call__(**kwargs)


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        pytest.param(None, 201, id="stored"),
        pytest.param(InvalidBackupArchiveError("bad"), 422, id="refused"),
    ],
)
def test_an_upload_holds_a_slot_until_it_ends(
    error: Exception | None, status_code: int
) -> None:
    admission = ArchiveUploadAdmission(limit=1)
    use_case = _SlotProbingUpload(admission, error=error)
    app = _app(member=True, allow=True, upload=use_case)
    _with_admission(app, admission)
    client = _client(app)

    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart())

    assert resp.status_code == status_code
    assert use_case.held_a_slot == [True]
    with admission.slot():  # free again
        pass


class _HeldLifecycleLock(LifecycleLock):
    """A server lock another lifecycle operation holds past the acquire budget.

    Gives up the way PgLifecycleLock's bounded acquire does.
    """

    def hold(
        self, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[HeldLifecycleLock]:
        raise ServerBusyError(str(server_id.value))


def _valid_archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="server.properties")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"k=v"))
    return buf.getvalue()


def test_upload_while_the_server_lock_is_held_is_409_server_busy() -> None:
    # The upload takes the lifecycle lock, so a long delete, restore or backup holding
    # it surfaces the same retryable 409 the other backup routes give, not a 500. The
    # server is of the caller's community: another community's is not found before the
    # lock.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    servers = FakeServerRepository()
    servers.seed(_stopped_server(community_id, server_id))
    upload = UploadBackup(
        uow=ServersFakeUnitOfWork(servers=servers),
        backup_store=FakeBackupArchiveStore(),
        clock=ServersFakeClock(_NOW),
        lifecycle_lock=_HeldLifecycleLock(),
    )
    app = _app(member=True, allow=True)
    cast(FastAPI, app).dependency_overrides[get_upload_backup] = lambda: upload
    client = _client(app)
    files = {"file": ("backup.tar.gz", _valid_archive(), "application/gzip")}
    resp = client.post(_url(community_id, server_id, "/upload"), files=files)
    assert resp.status_code == 409
    assert resp.json()["reason"] == "server_busy"


# The upload reads the part where the request spooled it, a chunk at a time, to validate
# it and then to store it, and never holds the whole part in memory. The archive holds
# random bytes, which gzip cannot shrink, so the upload is as large as what it holds.

_STREAMED_BYTES = 48 * archive_cap_shapes.MIB
# The most the upload may hold at once: a few of its 1 MiB reads, of the spool
# and of the decompressed stream, and the multipart parser's own buffer.
_STREAMED_PEAK = 12 * archive_cap_shapes.MIB


async def test_an_upload_is_validated_and_stored_from_its_spool(
    shared_app: FastAPI, body_credential: dict[str, str], tmp_path: Path
) -> None:
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    servers = FakeServerRepository()
    servers.seed(_stopped_server(community_id, server_id))
    backups = FakeBackupRepository()
    storage = FsStorage(tmp_path / "store")
    upload = UploadBackup(
        uow=ServersFakeUnitOfWork(servers=servers, backups=backups),
        backup_store=StorageBackupStoreAdapter(storage=storage),
        clock=ServersFakeClock(_NOW),
    )
    app = _app(member=True, allow=True)
    cast(FastAPI, app).dependency_overrides[get_upload_backup] = lambda: upload
    payload = tmp_path / "backup.tar.gz"
    with tarfile.open(payload, "w:gz", compresslevel=1) as tar:
        info = tarfile.TarInfo("world/region/r.0.0.mca")
        info.size = _STREAMED_BYTES
        tar.addfile(info, io.BytesIO(random.randbytes(_STREAMED_BYTES)))
    headers, body = multipart_from(payload, filename="backup.tar.gz")

    async with app_lifespan(shared_app):
        result, peak = await traced_peak(
            _request(
                app,
                "POST",
                _url(community_id, server_id, "/upload"),
                body,
                headers={**headers, **body_credential},
            )
        )

    assert result.status == 201, result.body
    assert peak < _STREAMED_PEAK, peak
    [row] = await backups.list_for_server(ServerId(server_id))
    stored = hashlib.sha256()
    async for chunk in storage.open_backup(
        StorageCommunityId(community_id),
        StorageServerId(server_id),
        BackupKey(row.storage_ref),
    ):
        stored.update(chunk)
    assert stored.digest() == hashlib.sha256(payload.read_bytes()).digest()


# Restore and the health probe judge every member by one rule on both backends. An
# archive the upload accepted but that rule refuses would get a 201 and a row, then fail
# only at restore or sweep as unreadable. So the upload refuses it with the same rule,
# before anything is stored.


def _member(name: str, kind: bytes = tarfile.REGTYPE, linkname: str = "") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name=name)
        info.type = kind
        info.linkname = linkname
        data = b"x" if kind == tarfile.REGTYPE else b""
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data) if data else None)
    return buf.getvalue()


def _upload_through_the_route(
    content: bytes,
) -> tuple[httpx2.Response, FakeBackupArchiveStore, FakeBackupRepository, uuid.UUID]:
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    servers = FakeServerRepository()
    servers.seed(_stopped_server(community_id, server_id))
    backups = FakeBackupRepository()
    store = FakeBackupArchiveStore()
    upload = UploadBackup(
        uow=ServersFakeUnitOfWork(servers=servers, backups=backups),
        backup_store=store,
        clock=ServersFakeClock(_NOW),
    )
    app = _app(member=True, allow=True)
    cast(FastAPI, app).dependency_overrides[get_upload_backup] = lambda: upload
    client = _client(app)
    files = {"file": ("backup.tar.gz", content, "application/gzip")}
    resp = client.post(_url(community_id, server_id, "/upload"), files=files)
    return resp, store, backups, server_id


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_member("world//level.dat"), id="empty-segment"),
        pytest.param(_member("world/./level.dat"), id="interior-dot"),
        pytest.param(_member("././level.dat"), id="repeated-dot-slash"),
        pytest.param(_member("world/.", tarfile.DIRTYPE), id="trailing-dot"),
        pytest.param(_member("world/../escape"), id="dot-dot"),
        pytest.param(_member("/etc/passwd"), id="absolute"),
        pytest.param(_member("link", tarfile.SYMTYPE, "level.dat"), id="symlink"),
        pytest.param(_member("hard", tarfile.LNKTYPE, "level.dat"), id="hardlink"),
        pytest.param(_member("dev/null", tarfile.CHRTYPE), id="char-device"),
        pytest.param(_member("dev/sda", tarfile.BLKTYPE), id="block-device"),
        pytest.param(_member("pipe", tarfile.FIFOTYPE), id="fifo"),
    ],
)
def test_upload_of_a_member_restore_refuses_is_422_and_stores_nothing(
    content: bytes,
) -> None:
    resp, store, backups, _ = _upload_through_the_route(content)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert store.stored == []
    assert backups.by_id == {}


def _members(*members: tuple[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, kind in members:
            info = tarfile.TarInfo(name=name)
            info.type = kind
            data = b"x" if kind == tarfile.REGTYPE else b""
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if data else None)
    return buf.getvalue()


_BOTH_WAYS = "unsafe member: 'a' is named both as a file and as a directory"


@pytest.mark.parametrize(
    ("content", "detail"),
    [
        pytest.param(
            _members(("a", tarfile.REGTYPE), ("a/b", tarfile.REGTYPE)),
            f"{_BOTH_WAYS} (above 'a/b')",
            id="file-then-below",
        ),
        pytest.param(
            _members(("a", tarfile.REGTYPE), ("a", tarfile.DIRTYPE)),
            _BOTH_WAYS,
            id="file-then-directory",
        ),
        pytest.param(
            _members(("a/b", tarfile.REGTYPE), ("a", tarfile.REGTYPE)),
            f"{_BOTH_WAYS} (above 'a/b')",
            id="below-then-file",
        ),
        pytest.param(
            _members(("a", tarfile.DIRTYPE), ("a", tarfile.REGTYPE)),
            _BOTH_WAYS,
            id="directory-then-file",
        ),
    ],
)
def test_upload_of_a_path_named_both_as_a_file_and_a_directory_is_422(
    content: bytes, detail: str
) -> None:
    # No restore can hold a file and a directory at one path, in either order,
    # so the upload refuses the archive before storing it.
    resp, store, backups, _ = _upload_through_the_route(content)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert resp.json()["detail"] == detail
    assert store.stored == []
    assert backups.by_id == {}


def _cut_inside_a_member() -> bytes:
    """A gzip tar cut inside its one member's data.

    The payload is seeded and compressible, so the cut is in the deflate stream
    on every run.
    """

    payload = bytes(random.Random(3769).choices(b"abcdefgh", k=64 * 1024))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(name="world/level.dat")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    archive = buf.getvalue()
    return archive[: len(archive) // 2]


@pytest.mark.parametrize(
    "content",
    [
        # The gzip layer reports the cut as an EOFError, not a tarfile error.
        pytest.param(_cut_inside_a_member(), id="cut-inside-a-member"),
        # tarfile converts a GNU sparse PAX field with a bare int(): ValueError.
        pytest.param(_tar_gz_with_a_bad_sparse_field(), id="bad-sparse-field"),
        # Damage tarfile alone never reaches.
        *(
            pytest.param(content, id=damage)
            for damage, content in _DAMAGE_ONLY_THE_GZIP_END_SHOWS.items()
        ),
    ],
)
def test_upload_of_an_unreadable_archive_is_422_and_stores_nothing(
    content: bytes,
) -> None:
    # Reader failures that are not tarfile errors are refusals too, not a 500.
    resp, store, backups, _ = _upload_through_the_route(content)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert store.stored == []
    assert backups.by_id == {}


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
            "not a gzip tar archive",
            id="chain-of-extended-headers",
        ),
    ],
)
def test_upload_of_headers_tarfile_cannot_hold_is_422_and_stores_nothing(
    build: Callable[[], bytes], detail: str
) -> None:
    # Headers over the walk's limits are named in the detail, as at the file extract; a
    # chain of extended headers tarfile cannot read is refused as no archive.
    resp, store, backups, _ = _upload_through_the_route(build())

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert resp.json()["detail"] == detail
    assert store.stored == []
    assert backups.by_id == {}


@pytest.mark.parametrize(
    ("content", "detail"),
    [
        pytest.param(
            _member("world//level.dat"),
            "unsafe member: 'world//level.dat' has an empty or '.' segment",
            id="name-shape",
        ),
        pytest.param(
            _member("link", tarfile.SYMTYPE, "level.dat"),
            "unsafe member: 'link' is not a regular file or directory",
            id="member-type",
        ),
    ],
)
def test_upload_refusal_detail_names_the_member_and_the_reason(
    content: bytes, detail: str
) -> None:
    # The operator has to find the one member to fix, so the 422
    # carries the refusal as the problem ``detail``, beside the same reason code.
    resp, _, _, _ = _upload_through_the_route(content)

    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_archive"
    assert resp.json()["detail"] == detail


_LONG_NAME = "a" * 65_536


@pytest.mark.parametrize(
    ("content", "name", "reason"),
    [
        pytest.param(
            _member(_LONG_NAME, tarfile.SYMTYPE, "level.dat"),
            _LONG_NAME,
            "is not a regular file or directory",
            id="symlink",
        ),
        pytest.param(
            _member(f"world/../{_LONG_NAME}"),
            f"world/../{_LONG_NAME}",
            "is absolute or has a '..' component",
            id="dot-dot",
        ),
    ],
)
def test_upload_refusal_detail_bounds_a_long_member_name(
    content: bytes, name: str, reason: str
) -> None:
    # A PAX long name compresses to almost nothing, so echoing it in full would
    # amplify a ~200-byte upload into a 64 KiB problem body.
    resp, _, _, _ = _upload_through_the_route(content)

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert len(detail) < 512
    assert detail.startswith(f"unsafe member: {name[:256]!r}")
    assert f"(truncated, {len(name)} chars)" in detail
    assert detail.endswith(reason)


def _archive_of(*names: str) -> bytes:
    """A gzip tar of ``names``: a directory for a name ending in ``/``."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in names:
            info = tarfile.TarInfo(name=name)
            if name.endswith("/"):
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
    return buf.getvalue()


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(_archive_of("server.properties", "world/"), id="plain"),
        pytest.param(
            _archive_of("./server.properties", "./world/", "./world/level.dat"),
            id="leading-dot-slash",
        ),
        pytest.param(_archive_of("./", "./server.properties"), id="root-entry"),
    ],
)
def test_upload_of_a_restorable_archive_is_201_and_stored(content: bytes) -> None:
    resp, store, backups, server_id = _upload_through_the_route(content)

    assert resp.status_code == 201
    assert store.stored == [ServerId(server_id)]
    assert len(backups.by_id) == 1


@pytest.mark.parametrize("produce", _TAR_GZ_PRODUCERS)
def test_upload_of_a_tar_gz_from_each_producer_is_201_and_stored(
    produce: Callable[[Path], bytes], tmp_path: Path
) -> None:
    # Read on to the gzip end, a real producer's archive still passes.
    resp, store, backups, server_id = _upload_through_the_route(produce(tmp_path))

    assert resp.status_code == 201
    assert store.stored == [ServerId(server_id)]
    assert len(backups.by_id) == 1


def test_upload_unknown_server_is_404() -> None:
    use_case = _FakeUseCase(error=ServerNotFoundError("x"))
    app = _app(member=True, allow=True, upload=use_case)
    client = _client(app)
    resp = client.post(_url(uuid.uuid4(), uuid.uuid4(), "/upload"), files=_multipart())
    assert resp.status_code == 404


def test_member_without_permission_gets_403_on_statistics() -> None:
    app = _app(member=True, allow=False, statistics=_FakeUseCase())
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/statistics"))
    assert resp.status_code == 403


def test_statistics_returns_aggregate() -> None:
    use_case = _FakeUseCase(result=_stats())
    app = _app(member=True, allow=True, statistics=use_case)
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/statistics"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert body["total_bytes"] == 30
    assert body["unknown_size_count"] == 1
    # Canonical RFC 3339 UTC form: the ``Z`` suffix, not ``+00:00``.
    assert body["newest"] == "2026-06-04T12:00:00Z"


def test_statistics_unknown_server_is_404() -> None:
    use_case = _FakeUseCase(error=ServerNotFoundError("x"))
    app = _app(member=True, allow=True, statistics=use_case)
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/statistics"))
    assert resp.status_code == 404


def test_statistics_storage_unavailable_is_503_with_reason() -> None:
    # Statistics shares the listing's backfill, so it shares its outage answer, rather
    # than a total silently missing the rows the store could not size.
    use_case = _FakeUseCase(error=BackupStorageUnavailableError("x"))
    app = _app(member=True, allow=True, statistics=use_case)
    client = _client(app)
    resp = client.get(_url(uuid.uuid4(), uuid.uuid4(), "/statistics"))
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_global_statistics_requires_platform_admin() -> None:
    use_case = _FakeUseCase(result=_stats())
    app = _app(member=True, allow=True, global_statistics=use_case, is_admin=False)
    client = _client(app)
    resp = client.get("/api/backups/statistics")
    assert resp.status_code == 403


def test_global_statistics_admin_returns_aggregate() -> None:
    use_case = _FakeUseCase(result=_stats())
    app = _app(member=True, allow=True, global_statistics=use_case, is_admin=True)
    client = _client(app)
    resp = client.get("/api/backups/statistics")
    assert resp.status_code == 200
    assert resp.json()["count"] == 2


def test_put_retention_non_member_is_404() -> None:
    app = _app(member=False, allow=True, set_retention=_FakeUseCase())
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4(), "/retention"), json={"keep_last": 3}
    )
    assert resp.status_code == 404


def test_put_retention_without_permission_is_403() -> None:
    app = _app(member=True, allow=False, set_retention=_FakeUseCase())
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4(), "/retention"), json={"keep_last": 3}
    )
    assert resp.status_code == 403


def test_put_retention_returns_the_saved_policy() -> None:
    use_case = _FakeUseCase(result=RetentionPolicy.from_fields(keep_last=3))
    app = _app(member=True, allow=True, set_retention=use_case)
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4(), "/retention"), json={"keep_last": 3}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["keep_last"] == 3
    assert (body["daily"], body["weekly"], body["monthly"]) == (None, None, None)
    # The raw fields are forwarded to the use case (validation lives there).
    assert use_case.calls[0]["keep_last"] == 3


def test_put_retention_tiered_returns_the_saved_policy() -> None:
    use_case = _FakeUseCase(
        result=RetentionPolicy.from_fields(daily=7, weekly=4, monthly=6)
    )
    app = _app(member=True, allow=True, set_retention=use_case)
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4(), "/retention"),
        json={"daily": 7, "weekly": 4, "monthly": 6},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["keep_last"] is None
    assert (body["daily"], body["weekly"], body["monthly"]) == (7, 4, 6)


def test_put_retention_records_set_retention_audit() -> None:
    # A retention policy write is a privileged mutation: it is audited with the acting
    # user and targets the server, so the user behind the actor-None backup:delete prune
    # rows stays recoverable.
    server_id = uuid.uuid4()
    community_id = uuid.uuid4()
    use_case = _FakeUseCase(result=RetentionPolicy.from_fields(keep_last=3))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, set_retention=use_case, recorder=recorder)
    client = _client(app)
    resp = client.put(
        _url(community_id, server_id, "/retention"), json={"keep_last": 3}
    )
    assert resp.status_code == 200
    assert [e.operation for e in recorder.events] == [ops.BACKUP_SET_RETENTION]
    event = recorder.events[0]
    assert event.outcome is Outcome.SUCCESS
    assert isinstance(event.actor_id, uuid.UUID)
    assert event.community_id == community_id
    assert event.target_type == ops.TARGET_SERVER
    assert event.target_id == server_id


def test_put_retention_failure_is_not_audited() -> None:
    use_case = _FakeUseCase(error=InvalidRetentionPolicyError("x"))
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, set_retention=use_case, recorder=recorder)
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4(), "/retention"), json={"keep_last": 0}
    )
    assert resp.status_code == 422
    assert recorder.events == []


def test_delete_retention_records_clear_retention_audit() -> None:
    server_id = uuid.uuid4()
    community_id = uuid.uuid4()
    use_case = _FakeUseCase()
    recorder = RecordingAuditRecorder()
    app = _app(member=True, allow=True, clear_retention=use_case, recorder=recorder)
    client = _client(app)
    resp = client.delete(_url(community_id, server_id, "/retention"))
    assert resp.status_code == 204
    assert [e.operation for e in recorder.events] == [ops.BACKUP_CLEAR_RETENTION]
    event = recorder.events[0]
    assert event.outcome is Outcome.SUCCESS
    assert isinstance(event.actor_id, uuid.UUID)
    assert event.community_id == community_id
    assert event.target_type == ops.TARGET_SERVER
    assert event.target_id == server_id


def test_put_retention_invalid_policy_is_422() -> None:
    use_case = _FakeUseCase(error=InvalidRetentionPolicyError("x"))
    app = _app(member=True, allow=True, set_retention=use_case)
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4(), "/retention"), json={"keep_last": 0}
    )
    assert resp.status_code == 422
    assert resp.json()["reason"] == "invalid_retention_policy"


def test_put_retention_unknown_server_is_404() -> None:
    use_case = _FakeUseCase(error=ServerNotFoundError("x"))
    app = _app(member=True, allow=True, set_retention=use_case)
    client = _client(app)
    resp = client.put(
        _url(uuid.uuid4(), uuid.uuid4(), "/retention"), json={"keep_last": 3}
    )
    assert resp.status_code == 404


class _RecordingPrunes(RetentionPrunes):
    """Records the servers whose prune a policy write starts, and runs none."""

    def __init__(self) -> None:
        super().__init__()
        self.started: list[ServerId] = []

    def start(
        self,
        prune: PruneScheduledBackups,
        *,
        community_id: ServerCommunityId,
        server_id: ServerId,
    ) -> None:
        self.started.append(server_id)


def test_put_retention_only_if_unset_refuses_a_policy_already_set() -> None:
    # A write that sets the policy only while none is set finds
    # one set since, such as from another session. It answers 409, the stored
    # policy stays, and no prune starts.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    servers = FakeServerRepository()
    stored = _stopped_server(community_id, server_id)
    stored.backup_retention = {"keep_last": 3}
    servers.seed(stored)
    uow = ServersFakeUnitOfWork(servers=servers)
    prunes = _RecordingPrunes()
    use_case = SetBackupRetention(
        uow=uow,
        prune=PruneScheduledBackups(
            uow=uow,
            backup_store=FakeBackupArchiveStore(),
            audit=RecordingAuditRecorder(),
            lifecycle_lock=FakeLifecycleLock(),
        ),
        prunes=prunes,
    )
    app = _app(member=True, allow=True, set_retention=use_case)
    client = _client(app)

    resp = client.put(
        _url(community_id, server_id, "/retention"),
        json={"keep_last": 1, "only_if_unset": True},
    )

    assert resp.status_code == 409
    assert resp.json()["reason"] == "retention_already_set"
    assert servers.by_id[ServerId(server_id)].backup_retention == {"keep_last": 3}
    assert prunes.started == []


@pytest.mark.parametrize("field", ["keep_last", "daily", "weekly", "monthly"])
def test_put_retention_refuses_a_count_over_the_bound(field: str) -> None:
    # A count over 10,000 is refused before the use case runs: nothing is stored and no
    # prune starts.
    community_id, server_id = uuid.uuid4(), uuid.uuid4()
    servers = FakeServerRepository()
    servers.seed(_stopped_server(community_id, server_id))
    uow = ServersFakeUnitOfWork(servers=servers)
    prunes = _RecordingPrunes()
    use_case = SetBackupRetention(
        uow=uow,
        prune=PruneScheduledBackups(
            uow=uow,
            backup_store=FakeBackupArchiveStore(),
            audit=RecordingAuditRecorder(),
            lifecycle_lock=FakeLifecycleLock(),
        ),
        prunes=prunes,
    )
    app = _app(member=True, allow=True, set_retention=use_case)
    client = _client(app)

    resp = client.put(_url(community_id, server_id, "/retention"), json={field: 10_001})

    assert resp.status_code == 422
    assert resp.json()["reason"] == "validation_error"
    assert servers.by_id[ServerId(server_id)].backup_retention is None
    assert prunes.started == []


def test_delete_retention_is_204_and_not_parsed_as_backup_id() -> None:
    # The literal "/backups/retention" path must route to the retention clear,
    # never be captured by the DELETE /backups/{backup_id} UUID parameter.
    use_case = _FakeUseCase()
    app = _app(member=True, allow=True, clear_retention=use_case)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), "/retention"))
    assert resp.status_code == 204
    assert len(use_case.calls) == 1


def test_delete_retention_without_permission_is_403() -> None:
    app = _app(member=True, allow=False, clear_retention=_FakeUseCase())
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), "/retention"))
    assert resp.status_code == 403


def test_delete_retention_unknown_server_is_404() -> None:
    use_case = _FakeUseCase(error=ServerNotFoundError("x"))
    app = _app(member=True, allow=True, clear_retention=use_case)
    client = _client(app)
    resp = client.delete(_url(uuid.uuid4(), uuid.uuid4(), "/retention"))
    assert resp.status_code == 404
