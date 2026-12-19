"""Endpoint tests for the resource pack library (issues #1176, #1177).

The HTTP boundary is exercised in-process via FastAPI's TestClient with the use
cases faked (NFR-TEST-1, no database). Verifies:

- upload 201, list 200, delete 204, download 200, public download 200;
- authorization gate (upload requires server:update in any community);
- error mapping (not found -> 404, permission denied -> 403, in use -> 409);
- public endpoint validates filename match (404 otherwise).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import random
import struct
import uuid
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast
from urllib.parse import quote, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import Outcome
from mc_server_dashboard_api.dependencies import (
    get_assign_resource_pack,
    get_audit_recorder,
    get_current_user,
    get_delete_resource_pack,
    get_download_resource_pack,
    get_get_resource_pack_assignment,
    get_list_resource_packs,
    get_plugin_and_pack_upload_admission,
    get_resource_pack_store,
    get_unassign_resource_pack,
    get_upload_resource_pack,
    require_server_update_in_any_community,
)
from mc_server_dashboard_api.http_streaming import ShortResponseBodyError
from mc_server_dashboard_api.servers.adapters.resource_pack_store import (
    ObjectResourcePackStore,
)
from mc_server_dashboard_api.servers.application.archive_validation import (
    ArchiveUploadAdmission,
)
from mc_server_dashboard_api.servers.application.resource_packs import (
    DeleteResourcePack,
    DownloadResourcePack,
    ListResourcePacks,
    UploadResourcePack,
)
from mc_server_dashboard_api.servers.domain.errors import (
    FileTooLargeError,
    PermissionDeniedError,
    PlatformManagedKeyError,
    ResourcePackInUseError,
    ResourcePackNotFoundError,
    ResourcePackStorageUnavailableError,
    ServerAssignedError,
    ServerBusyError,
    ServerFileStorageUnavailableError,
    ServerFilesUnsettledError,
    ServerNotFoundError,
    ServerPartlyDeletedError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackAssignment,
    ResourcePackId,
)
from tests.audit.fakes import RecordingAuditRecorder
from tests.identity.fakes import make_user
from tests.servers.fakes import FakeClock, FakeResourcePackStore, FakeUnitOfWork
from tests.servers.streamed_upload import multipart_from, traced_peak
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

_NOW = dt.datetime(2026, 6, 16, 12, 0, 0, tzinfo=dt.timezone.utc)
_PACK_ID = ResourcePackId(uuid.UUID("11111111-1111-1111-1111-111111111111"))


def _pack(
    *,
    pack_id: ResourcePackId | None = None,
    filename: str = "my-pack.zip",
    uploaded_by: uuid.UUID | None = None,
) -> ResourcePack:
    return ResourcePack(
        id=pack_id or _PACK_ID,
        filename=filename,
        display_name="My Pack",
        description=None,
        sha1_hash="abc123",
        sha256_hash="def456",
        size_bytes=1234,
        uploaded_by=uploaded_by or uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )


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


class _FakeDownloadUseCase:
    """Fake that returns a (stream, pack, size) tuple like DownloadResourcePack.

    Carries the real use case's exact call signature (#2522).

    ``error`` fails the call itself, modelling the size probe's outcome — the pack
    row or its blob already gone when the length is read. ``stream_error`` fails
    after the first chunk, once the headers are committed.

    ``open_error`` fails the stream on its FIRST iteration, yielding nothing, and
    is the shape the real store has (issue #2455): ``open`` performs no I/O, so a
    blob deleted after the size probe is missed there rather than at this call.
    """

    def __init__(
        self,
        *,
        pack: ResourcePack | None = None,
        data: bytes = b"zipdata",
        chunks: list[bytes] | None = None,
        error: Exception | None = None,
        declared: int | None = None,
        open_error: Exception | None = None,
        stream_error: Exception | None = None,
    ):
        self._pack = pack or _pack()
        self._chunks = [data] if chunks is None else chunks
        self._error = error
        self._declared = declared
        self._open_error = open_error
        self._stream_error = stream_error

    async def __call__(
        self,
        *,
        resource_pack_id: ResourcePackId,
        expected_filename: str | None = None,
    ) -> tuple[AsyncIterator[bytes], ResourcePack, int]:
        if self._error is not None:
            raise self._error

        async def _stream() -> AsyncIterator[bytes]:
            if self._open_error is not None:
                raise self._open_error
            for chunk in self._chunks:
                yield chunk
            if self._stream_error is not None:
                raise self._stream_error

        streamed = sum(len(chunk) for chunk in self._chunks)
        declared = streamed if self._declared is None else self._declared
        return _stream(), self._pack, declared


def _orphaned_row_download(pack: ResourcePack) -> DownloadResourcePack:
    """The real use case over a pack row whose blob is absent from the store.

    Unlike :class:`_FakeDownloadUseCase`, this drives the store seam, which is
    where the missing blob is detected (issue #2321).
    """

    uow = FakeUnitOfWork()
    uow.resource_packs.packs[pack.id] = pack
    return DownloadResourcePack(uow=uow, store=FakeResourcePackStore())


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _app(
    *,
    upload: _FakeUseCase | None = None,
    list_: _FakeUseCase | ListResourcePacks | None = None,
    delete: _FakeUseCase | DeleteResourcePack | None = None,
    download: _FakeDownloadUseCase | DownloadResourcePack | None = None,
    recorder: RecordingAuditRecorder | None = None,
    is_admin: bool = False,
    require_upload_perm: bool = True,
    store: FakeResourcePackStore | None = None,
) -> object:
    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user(is_platform_admin=is_admin)
    app.dependency_overrides[get_current_user] = lambda: user
    # The upload gate: if require_upload_perm is True, return the user (passes).
    # If False, raise 403 to simulate "no server:update in any community".
    if require_upload_perm:
        app.dependency_overrides[require_server_update_in_any_community] = lambda: user
    else:
        from fastapi import status

        from mc_server_dashboard_api.http_problem import problem

        async def _deny() -> None:
            raise problem(status.HTTP_403_FORBIDDEN, "forbidden")

        app.dependency_overrides[require_server_update_in_any_community] = _deny

    if upload is not None:
        app.dependency_overrides[get_upload_resource_pack] = lambda: upload
    if list_ is not None:
        app.dependency_overrides[get_list_resource_packs] = lambda: list_
    if delete is not None:
        app.dependency_overrides[get_delete_resource_pack] = lambda: delete
    if download is not None:
        app.dependency_overrides[get_download_resource_pack] = lambda: download
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    if store is not None:
        app.dependency_overrides[get_resource_pack_store] = lambda: store
    return app


class TestUploadEndpoint:
    def test_upload_201(self) -> None:
        p = _pack()
        uc = _FakeUseCase(result=p)
        recorder = RecordingAuditRecorder()
        app = _app(upload=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "My Pack"},
                files={
                    "file": (
                        "my-pack.zip",
                        io.BytesIO(b"PK\x03\x04"),
                        "application/zip",
                    )
                },
            )
        assert resp.status_code == 201
        body = resp.json()
        assert body["id"] == str(p.id.value)
        assert body["filename"] == "my-pack.zip"
        assert body["display_name"] == "My Pack"
        # Audit recorded
        assert len(recorder.events) == 1
        assert recorder.events[0].operation == ops.RESOURCE_PACK_UPLOAD
        assert recorder.events[0].outcome == Outcome.SUCCESS

    def test_upload_non_zip_422(self) -> None:
        uc = _FakeUseCase()
        app = _app(upload=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "Bad"},
                files={"file": ("bad.txt", io.BytesIO(b"data"), "text/plain")},
            )
        assert resp.status_code == 422

    def test_upload_too_large_413(self) -> None:
        uc = _FakeUseCase(error=FileTooLargeError("too big"))
        app = _app(upload=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "Big"},
                files={
                    "file": (
                        "big.zip",
                        io.BytesIO(b"PK\x03\x04"),
                        "application/zip",
                    )
                },
            )
        assert resp.status_code == 413

    def test_upload_storage_outage_is_503(self) -> None:
        # The blob goes to the store before the row is inserted, so an outage there
        # creates no pack and the upload is safe to send again (issue #2458):
        # 503 ``storage_unavailable``, not a generic 500 -- and nothing audited,
        # because no pack was created.
        uc = _FakeUseCase(error=ResourcePackStorageUnavailableError("down"))
        recorder = RecordingAuditRecorder()
        app = _app(upload=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "My Pack"},
                files={
                    "file": (
                        "my-pack.zip",
                        io.BytesIO(b"PK\x03\x04"),
                        "application/zip",
                    )
                },
            )
        assert resp.status_code == 503
        assert resp.json()["reason"] == "storage_unavailable"
        assert recorder.events == []

    def test_upload_while_every_plugin_and_pack_slot_is_held_is_503(self) -> None:
        # The resource-pack and plugin uploads read their zips on the
        # archive-validation pool, so they admit only a few at a time between
        # them and refuse the rest at once (issue #3917).
        uc = _FakeUseCase(result=_pack())
        admission = ArchiveUploadAdmission(limit=1)
        app = _app(upload=uc)
        cast(FastAPI, app).dependency_overrides[
            get_plugin_and_pack_upload_admission
        ] = lambda: admission

        with admission.slot(), TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "My Pack"},
                files={"file": ("my-pack.zip", b"PK\x03\x04", "application/zip")},
            )

        assert resp.status_code == 503
        assert resp.json()["reason"] == "upload_busy"
        assert uc.calls == []

    def test_upload_denied_403(self) -> None:
        uc = _FakeUseCase()
        app = _app(upload=uc, require_upload_perm=False)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "No Perm"},
                files={"file": ("pack.zip", io.BytesIO(b"data"), "application/zip")},
            )
        assert resp.status_code == 403


_UPLOAD_URL = "/api/resource-packs"


def _pack_with_a_header_before_its_start() -> bytes:
    """A pack whose member's header lies one byte before the start of the file.

    The end record declares the central directory one byte past where it lies, and
    ``zipfile`` shifts every header by that difference.
    """

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pack.mcmeta", '{"pack": {"pack_format": 15}}')
    pack = bytearray(buf.getvalue())
    declared = pack.rfind(b"PK\x05\x06") + 16
    (offset,) = struct.unpack_from("<I", pack, declared)
    struct.pack_into("<I", pack, declared, offset + 1)
    return bytes(pack)


class TestUploadCorruptZip:
    """A pack the zip reader cannot read is refused as a file that is no zip is,
    where it was a 500 (issue #4289).
    """

    @pytest.mark.parametrize(
        "pack",
        [
            pytest.param(_pack_with_a_header_before_its_start(), id="header-offset"),
        ],
    )
    def test_is_422(self, pack: bytes) -> None:
        store = FakeResourcePackStore()
        upload = UploadResourcePack(
            uow=FakeUnitOfWork(), store=store, clock=FakeClock(_NOW)
        )
        app = cast(FastAPI, _app())
        app.dependency_overrides[get_upload_resource_pack] = lambda: upload
        with TestClient(app) as client:
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "My Pack"},
                files={"file": ("my-pack.zip", pack, "application/zip")},
            )
        assert resp.status_code == 422
        assert resp.json()["reason"] == "invalid_resource_pack"
        assert store.blobs == {}


def _pack_with_mcmeta(mcmeta: str) -> bytes:
    """A pack holding ``mcmeta`` as its root pack.mcmeta, deflated so the upload
    stays under the body cap of a request that carries no credential.
    """

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pack.mcmeta", mcmeta)
    return buf.getvalue()


class TestUploadUnparsablePackMcmeta:
    """A pack.mcmeta the JSON parser refuses with an error other than a decode
    error is refused as invalid JSON is, where it was a 500 (issue #4336).
    """

    @pytest.mark.parametrize(
        "mcmeta",
        [
            pytest.param(
                '{"pack": {"pack_format": ' + "1" * 5000 + "}}", id="huge-integer"
            ),
            pytest.param("[" * 200_000, id="deep-nesting"),
        ],
    )
    def test_is_422(self, mcmeta: str) -> None:
        store = FakeResourcePackStore()
        upload = UploadResourcePack(
            uow=FakeUnitOfWork(), store=store, clock=FakeClock(_NOW)
        )
        app = cast(FastAPI, _app())
        app.dependency_overrides[get_upload_resource_pack] = lambda: upload
        with TestClient(app) as client:
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "My Pack"},
                files={
                    "file": (
                        "my-pack.zip",
                        _pack_with_mcmeta(mcmeta),
                        "application/zip",
                    )
                },
            )
        assert resp.status_code == 422
        assert resp.json()["reason"] == "invalid_resource_pack"
        assert store.blobs == {}


def _wrapped_pack_with_a_long_cp437_name() -> bytes:
    """A pack wrapped in a folder, with a member whose name is 22000 cp437 bytes.

    Each ``\\xb0`` reads as ``░``, three bytes in UTF-8, so the repacked name is
    66000 bytes, past the 65535 a zip header holds. ``zipfile`` writes a name
    that is not ASCII as UTF-8, so the name is written in ASCII and its bytes
    replaced after.
    """

    placeholder = "x" * 22_000
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "my-pack/pack.mcmeta", '{"pack": {"pack_format": 15, "description": "x"}}'
        )
        zf.writestr("my-pack/" + placeholder, "a")
    return buf.getvalue().replace(placeholder.encode(), b"\xb0" * len(placeholder))


class TestUploadLongMemberName:
    """A folder-wrapped pack with a member name too long to repack is refused,
    where it was a 500 (issue #4341).
    """

    def test_is_422(self) -> None:
        store = FakeResourcePackStore()
        upload = UploadResourcePack(
            uow=FakeUnitOfWork(), store=store, clock=FakeClock(_NOW)
        )
        app = cast(FastAPI, _app())
        app.dependency_overrides[get_upload_resource_pack] = lambda: upload
        with TestClient(app) as client:
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "My Pack"},
                files={
                    "file": (
                        "my-pack.zip",
                        _wrapped_pack_with_a_long_cp437_name(),
                        "application/zip",
                    )
                },
            )
        assert resp.status_code == 422
        assert resp.json()["reason"] == "invalid_resource_pack"
        assert store.blobs == {}


class TestUploadFilename:
    """The upload filename ends up in the object key, the public download URL and
    the GC's log lines, so the upload refuses one they cannot carry (issue #3907).
    """

    @pytest.mark.parametrize(("filename", "charset"), refused_filenames(".zip"))
    def test_refuses_a_filename_a_key_or_url_cannot_carry(
        self, filename: bytes, charset: str | None
    ) -> None:
        uc = _FakeUseCase(result=_pack())
        app = _app(upload=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = post_raw_upload(
                client,
                _UPLOAD_URL,
                filename,
                fields={"display_name": b"My Pack"},
                charset=charset,
            )
        assert resp.status_code == 422
        assert resp.json()["reason"] == "invalid_filename"
        assert uc.calls == []

    @pytest.mark.parametrize("filename", accepted_filenames(".zip"))
    def test_accepts_a_unicode_filename(self, filename: str) -> None:
        uc = _FakeUseCase(result=_pack(filename=filename))
        app = _app(upload=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = post_raw_upload(
                client,
                _UPLOAD_URL,
                f'"{filename}"'.encode(),
                fields={"display_name": b"My Pack"},
            )
        assert resp.status_code == 201
        assert [call["filename"] for call in uc.calls] == [filename]


class TestUploadDisplayName:
    """The display name is shown in the library and typed to confirm a delete, so
    it carries no control character and has a bound (issue #3922).
    """

    @pytest.mark.parametrize(("display_name", "charset"), refused_display_names())
    def test_refuses_a_display_name(
        self, display_name: bytes, charset: str | None
    ) -> None:
        uc = _FakeUseCase(result=_pack())
        app = _app(upload=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = post_raw_upload(
                client,
                _UPLOAD_URL,
                b'"pack.zip"',
                fields={"display_name": display_name},
                charset=charset,
            )
        assert resp.status_code == 422
        assert resp.json()["reason"] == "invalid_display_name"
        assert uc.calls == []

    @pytest.mark.parametrize(("display_name", "stored"), accepted_display_names())
    def test_stores_a_display_name_stripped(
        self, display_name: str, stored: str
    ) -> None:
        uc = _FakeUseCase(result=_pack())
        app = _app(upload=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = post_raw_upload(
                client,
                _UPLOAD_URL,
                b'"pack.zip"',
                fields={"display_name": display_name.encode()},
            )
        assert resp.status_code == 201
        assert [call["display_name"] for call in uc.calls] == [stored]


def _legacy_pack(filename: str) -> tuple[FakeUnitOfWork, FakeResourcePackStore]:
    """A pack stored before the upload refused its filename (issue #3907)."""

    pack = _pack(filename=filename)
    uow = FakeUnitOfWork()
    uow.resource_packs.packs[pack.id] = pack
    store = FakeResourcePackStore()
    store.blobs[(pack.id, filename)] = b"PK\x03\x04"
    return uow, store


class TestLegacyFilename:
    """A pack whose name the upload now refuses still lists and downloads.

    The check is the upload's alone (issue #3907): rows stored before it keep their
    names, and every read path serves them as before.
    """

    @pytest.mark.parametrize("filename", ["a\nb.zip", "a\x1bb.zip", "a/b.zip"])
    def test_lists_and_downloads(self, filename: str) -> None:
        uow, store = _legacy_pack(filename)
        app = _app(
            list_=ListResourcePacks(uow=uow),
            download=DownloadResourcePack(uow=uow, store=store),
        )
        with TestClient(app) as client:  # type: ignore[arg-type]
            listed = client.get("/api/resource-packs")
            downloaded = client.get(f"/api/resource-packs/{_PACK_ID.value}/download")
        assert listed.status_code == 200
        assert [p["filename"] for p in listed.json()["resource_packs"]] == [filename]
        assert downloaded.status_code == 200
        assert downloaded.content == b"PK\x03\x04"

    @pytest.mark.parametrize(
        "filename",
        [
            "a\nb.zip",
            "a\x1bb.zip",
            # A name with a ``/`` is served too (issue #3922): its URL is the one
            # written to server.properties, so a 404 there breaks the server's pack.
            "a/b.zip",
            "/a.zip",
            "../../x.zip",
        ],
    )
    def test_public_download_serves_it(self, filename: str) -> None:
        uow, store = _legacy_pack(filename)
        app = _app(
            list_=ListResourcePacks(uow=uow),
            download=DownloadResourcePack(uow=uow, store=store),
        )
        with TestClient(app) as client:  # type: ignore[arg-type]
            [listed] = client.get("/api/resource-packs").json()["resource_packs"]
            # The URL the API hands out, which assign writes to server.properties.
            resp = client.get(urlsplit(listed["download_url"]).path)
        assert resp.status_code == 200
        assert resp.content == b"PK\x03\x04"

    def test_public_download_serves_a_slash_name_given_unescaped(self) -> None:
        # An edge or a client that decodes the ``%2F`` the URL carries still
        # reaches the pack.
        uow, store = _legacy_pack("a/b.zip")
        app = _app(download=DownloadResourcePack(uow=uow, store=store))
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{_PACK_ID.value}/a/b.zip")
        assert resp.status_code == 200
        assert resp.content == b"PK\x03\x04"


class TestListEndpoint:
    def test_list_200(self) -> None:
        packs = [
            _pack(filename="a.zip"),
            _pack(filename="b.zip", pack_id=ResourcePackId.new()),
        ]
        uc = _FakeUseCase(result=packs)
        app = _app(list_=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get("/api/resource-packs")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["resource_packs"]) == 2

    def test_list_empty_200(self) -> None:
        uc = _FakeUseCase(result=[])
        app = _app(list_=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get("/api/resource-packs")
        assert resp.status_code == 200
        assert resp.json()["resource_packs"] == []


class TestDeleteEndpoint:
    def test_delete_204(self) -> None:
        uc = _FakeUseCase()
        recorder = RecordingAuditRecorder()
        app = _app(delete=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(f"/api/resource-packs/{_PACK_ID.value}")
        assert resp.status_code == 204
        assert len(recorder.events) == 1
        assert recorder.events[0].operation == ops.RESOURCE_PACK_DELETE

    def test_delete_not_found_404(self) -> None:
        uc = _FakeUseCase(error=ResourcePackNotFoundError("not found"))
        app = _app(delete=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(f"/api/resource-packs/{uuid.uuid4()}")
        assert resp.status_code == 404

    def test_delete_forbidden_403(self) -> None:
        uc = _FakeUseCase(error=PermissionDeniedError("nope"))
        app = _app(delete=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(f"/api/resource-packs/{uuid.uuid4()}")
        assert resp.status_code == 403

    def test_delete_in_use_409(self) -> None:
        uc = _FakeUseCase(error=ResourcePackInUseError("in use"))
        app = _app(delete=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(f"/api/resource-packs/{uuid.uuid4()}")
        assert resp.status_code == 409

    def test_delete_whose_blob_cleanup_hit_a_storage_outage_is_204_then_404(
        self,
    ) -> None:
        # The real use case over a store that is down (issue #2458). The row is
        # deleted and committed before the blob is touched, so the outage cannot
        # fail the delete: 204, and a repeat is the plain 404 of a pack that is
        # gone. Answering 503 instead would promise a retry that can only 404.
        p = _pack()
        uow = FakeUnitOfWork()
        uow.resource_packs.packs[p.id] = p
        store = FakeResourcePackStore()

        async def _failing_delete(pack_id: ResourcePackId) -> None:
            raise ResourcePackStorageUnavailableError("down")

        store.delete = _failing_delete  # type: ignore[method-assign]
        app = _app(
            delete=DeleteResourcePack(uow=uow, store=store),
            recorder=RecordingAuditRecorder(),
            is_admin=True,
        )
        with TestClient(app) as client:  # type: ignore[arg-type]
            first = client.delete(f"/api/resource-packs/{p.id.value}")
            second = client.delete(f"/api/resource-packs/{p.id.value}")
        assert first.status_code == 204
        assert second.status_code == 404


class TestDownloadEndpoint:
    def test_download_200(self) -> None:
        p = _pack()
        uc = _FakeDownloadUseCase(pack=p, data=b"zipbytes")
        recorder = RecordingAuditRecorder()
        app = _app(download=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{p.id.value}/download")
        assert resp.status_code == 200
        assert resp.content == b"zipbytes"
        assert resp.headers["content-type"] == "application/zip"
        assert "attachment" in resp.headers["content-disposition"]
        assert len(recorder.events) == 1
        assert recorder.events[0].operation == ops.RESOURCE_PACK_DOWNLOAD

    def test_download_declares_no_store(self) -> None:
        # Pinned at the route, not at a transport, so a future auth change cannot
        # silently drop the header (issue #2491). Bearer is the only credential
        # this route accepts (``get_current_user``), so one is full coverage.
        p = _pack()
        uc = _FakeDownloadUseCase(pack=p, data=b"zipbytes")
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{p.id.value}/download")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"

    def test_download_declares_content_length_matching_streamed_bytes(self) -> None:
        # The load-bearing invariant (issue #2317): a declared length that
        # disagrees with the streamed byte count corrupts or hangs the response
        # over HTTP/2.
        p = _pack()
        chunks = [b"first-chunk", b"second-chunk", b"third"]
        uc = _FakeDownloadUseCase(pack=p, chunks=chunks)
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{p.id.value}/download")
        assert resp.status_code == 200
        assert resp.content == b"".join(chunks)
        assert int(resp.headers["content-length"]) == len(resp.content)

    def test_download_aborts_when_stream_ends_short_of_declared_length(self) -> None:
        # A delete or a prune racing an in-flight download can remove the blob
        # between size() and the first chunk (issue #2337), leaving the body short
        # of the declared Content-Length. A real server (uvicorn + h11) already
        # rejects that at the wire; counting the bytes names the mismatch here
        # instead, so the invariant holds without depending on the ASGI server.
        p = _pack()
        uc = _FakeDownloadUseCase(pack=p, chunks=[b"first-chunk"], declared=1024)
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            with pytest.raises(ShortResponseBodyError):
                client.get(f"/api/resource-packs/{p.id.value}/download")

    def test_download_aborts_when_the_blob_disappears_mid_stream(self) -> None:
        # The other half of the same race (issue #2337): the read fails once the
        # stream is open and the store seam translates it to
        # ResourcePackNotFoundError (issue #2321). The headers are already on the
        # wire, so there is no 404 to send — the response must abort rather than
        # end quietly short.
        p = _pack()
        uc = _FakeDownloadUseCase(
            pack=p,
            chunks=[b"first-chunk"],
            declared=1024,
            stream_error=ResourcePackNotFoundError("gone"),
        )
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            with pytest.raises(ResourcePackNotFoundError):
                client.get(f"/api/resource-packs/{p.id.value}/download")

    def test_download_not_found_404(self) -> None:
        uc = _FakeDownloadUseCase(error=ResourcePackNotFoundError("nope"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{uuid.uuid4()}/download")
        assert resp.status_code == 404

    def test_download_of_a_row_whose_blob_is_missing_404(self) -> None:
        # An orphaned row is not retrievable, so it reports 404 rather than the
        # 500 a storage error crossing the store seam would produce (issue #2321),
        # and no download is audited as a success.
        p = _pack()
        recorder = RecordingAuditRecorder()
        app = _app(download=_orphaned_row_download(p), recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{p.id.value}/download")
        assert resp.status_code == 404
        assert recorder.events == []

    def test_download_of_a_blob_deleted_before_the_first_read_is_404(self) -> None:
        # The same race one step later, and the shape the real store has (issue
        # #2455): ``open`` does no I/O, so a delete landing after the size probe is
        # missed on the stream's FIRST iteration. Starlette writes the status and
        # Content-Length before it touches the body iterator, so that miss used to
        # arrive as a 200 declaring a length the body could never deliver. The
        # route begins the stream first, which puts it back where a status can
        # still be chosen.
        p = _pack()
        recorder = RecordingAuditRecorder()
        uc = _FakeDownloadUseCase(
            pack=p, open_error=ResourcePackNotFoundError("gone"), declared=1024
        )
        app = _app(download=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{p.id.value}/download")
        assert resp.status_code == 404
        # It is the miss, not a truncated pack: nothing describes a representation...
        assert resp.headers["content-type"] != "application/zip"
        assert "content-disposition" not in resp.headers
        # ... and nothing was audited, exactly as for the 404 above.
        assert recorder.events == []

    def test_download_storage_outage_at_the_open_is_503(self) -> None:
        # The open reaches the store too, and now runs before any byte is on the
        # wire (issue #2455), so an outage that begins after the size probe can
        # still choose a retryable status rather than a generic 500.
        p = _pack()
        uc = _FakeDownloadUseCase(
            pack=p, open_error=ResourcePackStorageUnavailableError("down")
        )
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{p.id.value}/download")
        assert resp.status_code == 503
        assert resp.json()["reason"] == "storage_unavailable"

    def test_download_storage_outage_at_the_size_probe_is_503(self) -> None:
        # The probe sits in the same window and answers the same route, so one
        # outage must not be a 503 or a 500 depending on which call lost the race.
        uc = _FakeDownloadUseCase(error=ResourcePackStorageUnavailableError("down"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/resource-packs/{uuid.uuid4()}/download")
        assert resp.status_code == 503
        assert resp.json()["reason"] == "storage_unavailable"


class TestDownloadHeadProbe:
    # A resumable-download client asks HEAD first, to learn the size before
    # committing to a transfer (issue #2560). The route registered GET-only, so
    # that probe used to get a 405. Bearer is the only credential this route
    # accepts (``get_current_user``), so one is full coverage.

    # Present on the GET; accept-ranges / etag are absent — this route declares a
    # length but offers no resumption.
    _HEADERS_PRESENT = (
        "content-type",
        "content-length",
        "content-disposition",
        "cache-control",
    )
    _HEADERS_ABSENT = ("accept-ranges", "etag")

    def test_head_answers_the_gets_headers(self) -> None:
        p = _pack()
        uc = _FakeDownloadUseCase(pack=p, data=b"zipbytes")
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            served = client.get(f"/api/resource-packs/{p.id.value}/download")
            probed = client.head(f"/api/resource-packs/{p.id.value}/download")
        assert probed.status_code == served.status_code == 200
        # A HEAD carries the GET's headers and none of its bytes.
        assert probed.content == b""
        for name in self._HEADERS_PRESENT:
            assert probed.headers[name] == served.headers[name], name
        # The non-vacuous parity form (issue #2560): the header is absent on both
        # sides, not two ``.get()`` calls that both return None.
        for name in self._HEADERS_ABSENT:
            assert name not in probed.headers, name
            assert name not in served.headers, name

    def test_head_neither_opens_the_blob_nor_records_a_download(self) -> None:
        # The load-bearing half of the probe (issue #2560): the size is answered
        # from the store's HEAD already done in the use case, and the probe returns
        # before ``started()`` performs the body GET. ``open_error`` fires on the
        # stream's FIRST iteration, so a probe that never opens it stays 200; move
        # the probe past ``started()`` and this reddens to 404. A probe is not a
        # download either, so it records nothing.
        p = _pack()
        recorder = RecordingAuditRecorder()
        uc = _FakeDownloadUseCase(
            pack=p, open_error=ResourcePackNotFoundError("gone"), declared=1024
        )
        app = _app(download=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.head(f"/api/resource-packs/{p.id.value}/download")
        assert resp.status_code == 200
        assert int(resp.headers["content-length"]) == 1024
        assert recorder.events == []

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (None, 200),
            (ResourcePackNotFoundError("nope"), 404),
            (ResourcePackStorageUnavailableError("down"), 503),
        ],
    )
    def test_head_is_answered_exactly_like_the_get(
        self, error: Exception | None, expected: int
    ) -> None:
        # The probe is gated and error-mapped exactly like the download it probes.
        p = _pack()
        with TestClient(_app(download=_FakeDownloadUseCase(pack=p, error=error))) as c:  # type: ignore[arg-type]
            probed = c.head(f"/api/resource-packs/{p.id.value}/download")
        with TestClient(_app(download=_FakeDownloadUseCase(pack=p, error=error))) as c:  # type: ignore[arg-type]
            served = c.get(f"/api/resource-packs/{p.id.value}/download")
        assert probed.status_code == served.status_code == expected


class TestPublicDownloadEndpoint:
    def test_public_download_200(self) -> None:
        p = _pack(filename="my-pack.zip")
        uc = _FakeDownloadUseCase(pack=p, data=b"publiczip")
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 200
        assert resp.content == b"publiczip"
        assert resp.headers["content-type"] == "application/zip"

    def test_public_download_declares_content_length(self) -> None:
        # The Minecraft client fetches the pack from this route, so it needs the
        # declared size too (issue #2317).
        p = _pack(filename="my-pack.zip")
        chunks = [b"pack-head", b"pack-tail"]
        uc = _FakeDownloadUseCase(pack=p, chunks=chunks)
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 200
        assert resp.content == b"".join(chunks)
        assert int(resp.headers["content-length"]) == len(resp.content)

    def test_public_download_declares_a_cacheable_directive(self) -> None:
        # The origin states its own policy rather than leaving the URL's ``.zip``
        # suffix to decide it (issue #2562): undeclared, Cloudflare's extension
        # heuristic caches this route and injects a ``max-age=14400`` the origin
        # never sent. A pack is immutable — create and delete, no update — and the
        # game client verifies the body against ``resource-pack-sha1``, so the
        # max-age bounds only how long a deleted pack stays fetchable from an edge.
        p = _pack(filename="my-pack.zip")
        uc = _FakeDownloadUseCase(pack=p, data=b"publiczip")
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "public, max-age=3600, immutable"

    def test_public_download_aborts_when_stream_ends_short_of_declared_length(
        self,
    ) -> None:
        # The same race on the route every joining Minecraft client hits (issue
        # #2337): a body short of its declared Content-Length must fail rather
        # than pass for a complete pack.
        p = _pack(filename="my-pack.zip")
        uc = _FakeDownloadUseCase(pack=p, chunks=[b"pack-head"], declared=1024)
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            with pytest.raises(ShortResponseBodyError):
                client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")

    def test_public_download_wrong_filename_touches_no_store(self) -> None:
        # This route is unauthenticated, so an unknown caller can hammer it with
        # wrong filenames; each one must cost zero storage requests (issue #2322).
        # It also stays indistinguishable from an unknown pack id — same 404 body,
        # so the endpoint leaks no existence signal.
        p = _pack(filename="my-pack.zip")
        store = FakeResourcePackStore()
        store.blobs[(p.id, p.filename)] = b"publiczip"
        uow = FakeUnitOfWork()
        uow.resource_packs.packs[p.id] = p
        app = _app(download=DownloadResourcePack(uow=uow, store=store))
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{p.id.value}/wrong-name.zip")
            unknown = client.get(
                f"/api/public/resource-packs/{uuid.uuid4()}/wrong-name.zip"
            )
            wrong_filename_calls = list(store.calls)
            # The seed is genuinely reachable under its own filename, so the 404s
            # above are the wrong filename's doing and not an unstored pack — the
            # premise this test rests on, checked rather than assumed.
            stored = client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 404
        assert wrong_filename_calls == []
        assert resp.json() == unknown.json()
        assert stored.status_code == 200
        assert stored.content == b"publiczip"

    @pytest.mark.parametrize(
        "path",
        [
            pytest.param("x%2F..%2Fmy-pack.zip", id="dot-segment"),
            pytest.param(f"..%2F{uuid.uuid4()}%2Fmy-pack.zip", id="another-pack"),
            pytest.param("my-pack.zip%2F", id="trailing-slash"),
            pytest.param("my-pack.zip/x", id="extra-segment"),
        ],
    )
    def test_public_download_of_a_path_that_is_not_the_name_touches_no_store(
        self, path: str
    ) -> None:
        # The segment may now hold a ``/`` (issue #3922), but it is only ever
        # compared with the stored name: the key is built from the row, so a path
        # shaped like a traversal names nothing and costs no storage request.
        uow, store = _legacy_pack("my-pack.zip")
        app = _app(download=DownloadResourcePack(uow=uow, store=store))
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{_PACK_ID.value}/{path}")
        assert resp.status_code == 404
        assert resp.headers["cache-control"] == "no-store"
        assert store.calls == []

    def test_public_download_not_found_404(self) -> None:
        uc = _FakeDownloadUseCase(error=ResourcePackNotFoundError("nope"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{uuid.uuid4()}/any.zip")
        assert resp.status_code == 404

    def test_public_download_404_declares_no_store(self) -> None:
        # The 404 gets its own directive, not the 200's (issue #2562). A pack's id
        # and filename are both fixed at creation, so a URL that 404s can never
        # later become a 200 — there is nothing to gain by storing it, and leaving
        # it undeclared is what let the edge answer it for four hours.
        uc = _FakeDownloadUseCase(error=ResourcePackNotFoundError("nope"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{uuid.uuid4()}/any.zip")
        assert resp.status_code == 404
        assert resp.headers["cache-control"] == "no-store"

    def test_public_download_of_a_row_whose_blob_is_missing_404(self) -> None:
        # The route every joining Minecraft client hits: an orphaned row reports
        # 404, not 500 (issue #2321).
        p = _pack(filename="my-pack.zip")
        app = _app(download=_orphaned_row_download(p))
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 404

    def test_public_download_of_a_blob_deleted_before_the_first_read_is_404(
        self,
    ) -> None:
        # The same window on the route every joining Minecraft client hits (issue
        # #2455): the miss lands on the stream's first iteration, and must be the
        # 404 it is rather than a 200 declaring a length nothing will deliver.
        p = _pack(filename="my-pack.zip")
        uc = _FakeDownloadUseCase(
            pack=p, open_error=ResourcePackNotFoundError("gone"), declared=1024
        )
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 404
        assert resp.headers["content-type"] != "application/zip"
        assert "content-disposition" not in resp.headers

    def test_public_download_storage_outage_at_the_open_is_503(self) -> None:
        # A game client told "not found" would stop asking; 503 says the pack is
        # there and the fetch is worth retrying (issue #2455).
        p = _pack(filename="my-pack.zip")
        uc = _FakeDownloadUseCase(
            pack=p, open_error=ResourcePackStorageUnavailableError("down")
        )
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 503
        assert resp.json()["reason"] == "storage_unavailable"

    def test_public_download_storage_outage_at_the_size_probe_is_503(self) -> None:
        uc = _FakeDownloadUseCase(error=ResourcePackStorageUnavailableError("down"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{uuid.uuid4()}/any.zip")
        assert resp.status_code == 503
        assert resp.json()["reason"] == "storage_unavailable"

    def test_public_download_503_declares_no_store(self) -> None:
        # A 503 is a transient storage outage, so it must never be edge-cached
        # (issues #2562 / #2588 / #2589): this URL usually ends in ``.zip`` and is
        # the one URL a shared cache demonstrably stores, so a cached 503 would
        # amplify a brief outage into a multi-hour one for every joining player.
        # Mirrors the 404's ``no-store`` raise above.
        uc = _FakeDownloadUseCase(error=ResourcePackStorageUnavailableError("down"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(f"/api/public/resource-packs/{uuid.uuid4()}/any.zip")
        assert resp.status_code == 503
        assert resp.headers["cache-control"] == "no-store"


# A pack stored before the upload refused such names: its object key ends in
# it, and every store error names the key (issue #3922).
_LEGACY_NAME = "a\nINFO forged\x1b[2J.zip"
_PROBLEM_MEMBERS = {"type", "title", "status", "reason"}


def _object_store_download(*, blob: bool, abort_read: bool) -> DownloadResourcePack:
    """The real download over the object-store adapter, for a legacy-named pack."""

    pack = _pack(filename=_LEGACY_NAME)
    uow = FakeUnitOfWork()
    uow.resource_packs.packs[pack.id] = pack
    backing = FakeS3Store()
    key = f"resource-packs/{pack.id.value}/{_LEGACY_NAME}"
    if blob:
        backing.objects[key] = b"PK\x03\x04"
    if abort_read:
        backing.read_aborts[key] = [0]
    return DownloadResourcePack(
        uow=uow, store=ObjectResourcePackStore(fake_s3_factory(backing))
    )


class TestProblemBodyNamesNoKey:
    """A store error names its object key, which ends in the pack's filename. A
    problem body is built from its reason alone, so no key reaches a response
    (issue #3922).
    """

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param(f"/api/resource-packs/{_PACK_ID.value}/download", id="auth"),
            pytest.param(
                f"/api/public/resource-packs/{_PACK_ID.value}/"
                f"{quote(_LEGACY_NAME, safe='')}",
                id="public",
            ),
        ],
    )
    @pytest.mark.parametrize(
        ("blob", "abort_read", "status"),
        [
            pytest.param(False, False, 404, id="blob-missing"),
            pytest.param(True, True, 503, id="store-down"),
        ],
    )
    def test_a_download_error(
        self, url: str, blob: bool, abort_read: bool, status: int
    ) -> None:
        app = _app(download=_object_store_download(blob=blob, abort_read=abort_read))
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(url)
        assert resp.status_code == status
        assert set(resp.json()) == _PROBLEM_MEMBERS
        assert "forged" not in resp.text

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param(f"/api/resource-packs/{_PACK_ID.value}/download", id="auth"),
            pytest.param(
                f"/api/public/resource-packs/{_PACK_ID.value}/my-pack.zip",
                id="public",
            ),
        ],
    )
    def test_an_unhandled_download_error(self, url: str) -> None:
        key = f"resource-packs/{_PACK_ID.value}/{_LEGACY_NAME}"
        app = _app(download=_FakeDownloadUseCase(error=RuntimeError(key)))
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(url)
        assert resp.status_code == 500
        assert set(resp.json()) == _PROBLEM_MEMBERS
        assert "forged" not in resp.text

    def test_an_upload_storage_error(self) -> None:
        key = f"resource-packs/{_PACK_ID.value}/forged-pack.zip"
        uc = _FakeUseCase(error=ResourcePackStorageUnavailableError(key))
        app = _app(upload=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                "/api/resource-packs",
                data={"display_name": "My Pack"},
                files={"file": ("forged-pack.zip", b"PK\x03\x04", "application/zip")},
            )
        assert resp.status_code == 503
        assert set(resp.json()) == _PROBLEM_MEMBERS
        assert "forged" not in resp.text


class TestPublicDownloadHeadProbe:
    # The unauthenticated URL a Minecraft client fetches at join time (issue
    # #2632). It declares a ``Content-Length``, so a resumable-download client has
    # a real reason to probe it with HEAD first; the route registered GET-only, so
    # that probe used to get a 405. No credential gates this route, so status
    # coverage is by the use case's outcome, not by a caller identity.

    # Present on the GET; accept-ranges / etag are absent — this route declares a
    # length but offers no resumption.
    _HEADERS_PRESENT = (
        "content-type",
        "content-length",
        "content-disposition",
        "cache-control",
    )
    _HEADERS_ABSENT = ("accept-ranges", "etag")

    def test_head_answers_the_gets_headers(self) -> None:
        p = _pack(filename="my-pack.zip")
        url = f"/api/public/resource-packs/{p.id.value}/my-pack.zip"
        app = _app(download=_FakeDownloadUseCase(pack=p, data=b"publiczip"))
        with TestClient(app) as client:  # type: ignore[arg-type]
            served = client.get(url)
            probed = client.head(url)
        assert probed.status_code == served.status_code == 200
        # A HEAD carries the GET's headers and none of its bytes.
        assert probed.content == b""
        for name in self._HEADERS_PRESENT:
            assert probed.headers[name] == served.headers[name], name
        # The 200 carries the edge-cacheable directive the GET declares, so a
        # shared cache (issues #2588 / #2589) does not store the probe differently
        # from the download.
        assert probed.headers["cache-control"] == "public, max-age=3600, immutable"
        # The non-vacuous parity form (issue #2632): the header is absent on both
        # sides, not two ``.get()`` calls that both return None.
        for name in self._HEADERS_ABSENT:
            assert name not in probed.headers, name
            assert name not in served.headers, name

    def test_head_does_not_open_the_blob(self) -> None:
        # The load-bearing half of the probe (issue #2632): the size is answered
        # from the store's HEAD already done in the use case, and the probe returns
        # before ``started()`` performs the body GET. ``open_error`` fires on the
        # stream's FIRST iteration, so a probe that never opens it stays 200; move
        # the probe past ``started()`` and this reddens to 404.
        p = _pack(filename="my-pack.zip")
        uc = _FakeDownloadUseCase(
            pack=p, open_error=ResourcePackNotFoundError("gone"), declared=1024
        )
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.head(f"/api/public/resource-packs/{p.id.value}/my-pack.zip")
        assert resp.status_code == 200
        assert resp.content == b""
        assert int(resp.headers["content-length"]) == 1024

    def test_head_404_carries_the_gets_no_store(self) -> None:
        # The size-probe 404 declares its own directive, not the 200's (issue
        # #2562); the probe must not be cached differently from the download it
        # probes, so its 404 carries the same ``no-store`` (issue #2632).
        uc = _FakeDownloadUseCase(error=ResourcePackNotFoundError("nope"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            url = f"/api/public/resource-packs/{uuid.uuid4()}/any.zip"
            served = client.get(url)
            probed = client.head(url)
        assert probed.status_code == served.status_code == 404
        assert probed.headers["cache-control"] == served.headers["cache-control"]
        assert probed.headers["cache-control"] == "no-store"

    def test_head_503_carries_the_gets_no_store(self) -> None:
        # A transient 503 must not be edge-cached (issues #2562 / #2588 / #2589),
        # and the probe must not be cached differently from the download it probes,
        # so its 503 carries the same ``no-store`` as the GET.
        uc = _FakeDownloadUseCase(error=ResourcePackStorageUnavailableError("down"))
        app = _app(download=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            url = f"/api/public/resource-packs/{uuid.uuid4()}/any.zip"
            served = client.get(url)
            probed = client.head(url)
        assert probed.status_code == served.status_code == 503
        assert probed.headers["cache-control"] == served.headers["cache-control"]
        assert probed.headers["cache-control"] == "no-store"

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (None, 200),
            (ResourcePackNotFoundError("nope"), 404),
            (ResourcePackStorageUnavailableError("down"), 503),
        ],
    )
    def test_head_is_answered_exactly_like_the_get(
        self, error: Exception | None, expected: int
    ) -> None:
        # The probe is error-mapped exactly like the download it probes.
        p = _pack(filename="my-pack.zip")
        url = f"/api/public/resource-packs/{p.id.value}/my-pack.zip"
        with TestClient(_app(download=_FakeDownloadUseCase(pack=p, error=error))) as c:  # type: ignore[arg-type]
            probed = c.head(url)
        with TestClient(_app(download=_FakeDownloadUseCase(pack=p, error=error))) as c:  # type: ignore[arg-type]
            served = c.get(url)
        assert probed.status_code == served.status_code == expected


# ---------------------------------------------------------------------------
# Assignment endpoint tests (issue #1177)
# ---------------------------------------------------------------------------

_COMMUNITY_ID = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_SERVER_ID = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
_ASSIGN_PATH = f"/api/communities/{_COMMUNITY_ID}/servers/{_SERVER_ID}/resource-pack"


def _assignment_result(
    pack: ResourcePack | None = None,
) -> tuple[ResourcePackAssignment, ResourcePack]:
    p = pack or _pack()
    a = ResourcePackAssignment(
        server_id=__import__(
            "mc_server_dashboard_api.servers.domain.value_objects",
            fromlist=["ServerId"],
        ).ServerId(_SERVER_ID),
        resource_pack_id=p.id,
        require_resource_pack=False,
        resource_pack_prompt=None,
        assigned_by=uuid.uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    return a, p


def _assignment_app(
    *,
    assign: _FakeUseCase | None = None,
    unassign: _FakeUseCase | None = None,
    get_assignment: _FakeUseCase | None = None,
    recorder: RecordingAuditRecorder | None = None,
) -> object:
    from mc_server_dashboard_api.community.domain.permission_checker import (
        MembershipVisibility,
        PermissionChecker,
    )
    from mc_server_dashboard_api.dependencies import (
        get_membership_visibility,
        get_permission_checker,
    )

    app = _shared_app
    app.dependency_overrides.clear()
    user = make_user()
    app.dependency_overrides[get_current_user] = lambda: user

    if assign is not None:
        app.dependency_overrides[get_assign_resource_pack] = lambda: assign
    if unassign is not None:
        app.dependency_overrides[get_unassign_resource_pack] = lambda: unassign
    if get_assignment is not None:
        app.dependency_overrides[get_get_resource_pack_assignment] = lambda: (
            get_assignment
        )
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder

    # Bypass the two-layer permission check by overriding the visibility and
    # checker ports with always-allow fakes.
    class _AlwaysMember(MembershipVisibility):
        async def is_member(self, *, user_id: object, community_id: object) -> bool:
            return True

    class _AlwaysAllow(PermissionChecker):
        async def can(
            self, *, user: object, operation: object, resource: object
        ) -> bool:
            return True

    app.dependency_overrides[get_membership_visibility] = _AlwaysMember
    app.dependency_overrides[get_permission_checker] = _AlwaysAllow

    return app


class TestAssignEndpoint:
    def test_assign_200(self) -> None:
        p = _pack()
        result = _assignment_result(pack=p)
        uc = _FakeUseCase(result=result)
        recorder = RecordingAuditRecorder()
        app = _assignment_app(assign=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                _ASSIGN_PATH,
                json={
                    "resource_pack_id": str(p.id.value),
                    "require_resource_pack": False,
                },
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["resource_pack"]["id"] == str(p.id.value)
        assert body["require_resource_pack"] is False
        assert len(recorder.events) == 1
        assert recorder.events[0].operation == ops.RESOURCE_PACK_ASSIGN

    def test_assign_server_not_found_404(self) -> None:
        uc = _FakeUseCase(error=ServerNotFoundError("nope"))
        app = _assignment_app(assign=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                _ASSIGN_PATH,
                json={"resource_pack_id": str(uuid.uuid4())},
            )
        assert resp.status_code == 404

    def test_assign_pack_not_found_404(self) -> None:
        uc = _FakeUseCase(error=ResourcePackNotFoundError("nope"))
        app = _assignment_app(assign=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                _ASSIGN_PATH,
                json={"resource_pack_id": str(uuid.uuid4())},
            )
        assert resp.status_code == 404

    def test_assign_unsettled_409(self) -> None:
        uc = _FakeUseCase(error=ServerFilesUnsettledError("nope"))
        app = _assignment_app(assign=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                _ASSIGN_PATH,
                json={"resource_pack_id": str(uuid.uuid4())},
            )
        assert resp.status_code == 409

    def test_assign_busy_409(self) -> None:
        uc = _FakeUseCase(error=ServerBusyError("nope"))
        app = _assignment_app(assign=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                _ASSIGN_PATH,
                json={"resource_pack_id": str(uuid.uuid4())},
            )
        assert resp.status_code == 409

    def test_assign_properties_write_failure_is_503(self) -> None:
        # The server.properties write failed after the assignment committed (issue
        # #4496): the 503 the other working-set writes answer, not a generic 500
        # (issue #2458), and audited, as the assignment stands.
        uc = _FakeUseCase(error=WorkingSetSeedFailedError("nope"))
        recorder = RecordingAuditRecorder()
        app = _assignment_app(assign=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                _ASSIGN_PATH,
                json={"resource_pack_id": str(uuid.uuid4())},
            )
        assert resp.status_code == 503
        assert resp.json()["reason"] == "seed_failed"
        assert [(e.operation, e.outcome) for e in recorder.events] == [
            (ops.RESOURCE_PACK_ASSIGN, Outcome.SUCCESS)
        ]

    def test_assign_properties_read_outage_is_503(self) -> None:
        # The server.properties READ hit a store outage (issue #3233). It runs
        # before the assignment is upserted, so nothing changed.
        uc = _FakeUseCase(error=ServerFileStorageUnavailableError("nope"))
        recorder = RecordingAuditRecorder()
        app = _assignment_app(assign=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.post(
                _ASSIGN_PATH,
                json={"resource_pack_id": str(uuid.uuid4())},
            )
        assert resp.status_code == 503
        assert resp.json()["reason"] == "storage_unavailable"
        assert recorder.events == []


class TestUnassignEndpoint:
    def test_unassign_store_outage_is_503(self) -> None:
        # Reading or clearing server.properties hit a store outage (issue #3233).
        # Both precede the row's delete, so the assignment stands and unassigning
        # again is all the caller has to do.
        uc = _FakeUseCase(error=ServerFileStorageUnavailableError("nope"))
        recorder = RecordingAuditRecorder()
        app = _assignment_app(unassign=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(_ASSIGN_PATH)
        assert resp.status_code == 503
        assert resp.json()["reason"] == "storage_unavailable"
        assert recorder.events == []

    def test_unassign_204(self) -> None:
        uc = _FakeUseCase()
        recorder = RecordingAuditRecorder()
        app = _assignment_app(unassign=uc, recorder=recorder)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(_ASSIGN_PATH)
        assert resp.status_code == 204
        assert len(recorder.events) == 1
        assert recorder.events[0].operation == ops.RESOURCE_PACK_UNASSIGN

    def test_unassign_not_found_404(self) -> None:
        uc = _FakeUseCase(error=ResourcePackNotFoundError("nope"))
        app = _assignment_app(unassign=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(_ASSIGN_PATH)
        assert resp.status_code == 404

    def test_unassign_unsettled_409(self) -> None:
        uc = _FakeUseCase(error=ServerFilesUnsettledError("nope"))
        app = _assignment_app(unassign=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.delete(_ASSIGN_PATH)
        assert resp.status_code == 409


@pytest.mark.parametrize(
    ("route", "operation"),
    [
        ("assign", ops.RESOURCE_PACK_ASSIGN),
        ("unassign", ops.RESOURCE_PACK_UNASSIGN),
    ],
)
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ServerFilesUnsettledError, "server_unsettled"),
        (ServerAssignedError, "server_assigned"),
        (ServerPartlyDeletedError, "deletion_incomplete"),
    ],
)
def test_a_server_that_is_not_quiescent_is_409_and_denied(
    route: str, operation: str, error: type[Exception], reason: str
) -> None:
    # Not at rest; at rest, but the stop still holds its Worker for the final
    # snapshot, which would publish over the server.properties rewrite (issue
    # #3998); or its delete got past its prune (issue #4813). Each refusal is
    # audited DENIED against the server (issue #5031).
    uc = _FakeUseCase(error=error("nope"))
    recorder = RecordingAuditRecorder()
    if route == "assign":
        app = _assignment_app(assign=uc, recorder=recorder)
    else:
        app = _assignment_app(unassign=uc, recorder=recorder)
    with TestClient(app) as client:  # type: ignore[arg-type]
        if route == "assign":
            resp = client.post(
                _ASSIGN_PATH, json={"resource_pack_id": str(uuid.uuid4())}
            )
        else:
            resp = client.delete(_ASSIGN_PATH)
    assert resp.status_code == 409
    assert resp.json()["reason"] == reason
    assert [(e.operation, e.outcome, e.target_type) for e in recorder.events] == [
        (operation, Outcome.DENIED, ops.TARGET_SERVER)
    ]


@pytest.mark.parametrize("route", ["assign", "unassign"])
def test_a_server_properties_the_change_takes_past_4_mib_is_413(route: str) -> None:
    # The server.properties the change writes would be past 4 MiB, as written
    # or after the server's next start (issue #5125): the reason a file edit
    # and an import answer for that file, not the pack upload's too_large.
    uc = _FakeUseCase(error=FileTooLargeError("server-id"))
    recorder = RecordingAuditRecorder()
    if route == "assign":
        app = _assignment_app(assign=uc, recorder=recorder)
    else:
        app = _assignment_app(unassign=uc, recorder=recorder)
    with TestClient(app) as client:  # type: ignore[arg-type]
        if route == "assign":
            resp = client.post(
                _ASSIGN_PATH, json={"resource_pack_id": str(uuid.uuid4())}
            )
        else:
            resp = client.delete(_ASSIGN_PATH)
    assert resp.status_code == 413
    assert resp.json()["reason"] == "file_too_large"
    assert recorder.events == []


@pytest.mark.parametrize("route", ["assign", "unassign"])
def test_a_server_properties_java_7_or_8_reads_another_pack_in_is_422(
    route: str,
) -> None:
    # A Java the server may run on would read the pack keys otherwise than the
    # change writes them (issue #5120): the reason and key the files API
    # answers for that file. Nothing changed, so nothing is audited.
    uc = _FakeUseCase(error=PlatformManagedKeyError("resource-pack"))
    recorder = RecordingAuditRecorder()
    if route == "assign":
        app = _assignment_app(assign=uc, recorder=recorder)
    else:
        app = _assignment_app(unassign=uc, recorder=recorder)
    with TestClient(app) as client:  # type: ignore[arg-type]
        if route == "assign":
            resp = client.post(
                _ASSIGN_PATH, json={"resource_pack_id": str(uuid.uuid4())}
            )
        else:
            resp = client.delete(_ASSIGN_PATH)
    assert resp.status_code == 422
    assert resp.json()["reason"] == "platform_managed_key"
    assert resp.json()["key"] == "resource-pack"
    assert recorder.events == []


class TestGetAssignmentEndpoint:
    def test_get_200(self) -> None:
        p = _pack()
        result = _assignment_result(pack=p)
        uc = _FakeUseCase(result=result)
        app = _assignment_app(get_assignment=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(_ASSIGN_PATH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["resource_pack"]["id"] == str(p.id.value)

    def test_get_unassigned_200_null(self) -> None:
        # "No pack assigned" is a normal state of a valid server, not a missing
        # resource: return 200 with a null body, not 404 (issue #2238).
        uc = _FakeUseCase(result=None)
        app = _assignment_app(get_assignment=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(_ASSIGN_PATH)
        assert resp.status_code == 200
        assert resp.json() is None

    def test_get_server_not_found_404(self) -> None:
        uc = _FakeUseCase(error=ServerNotFoundError("nope"))
        app = _assignment_app(get_assignment=uc)
        with TestClient(app) as client:  # type: ignore[arg-type]
            resp = client.get(_ASSIGN_PATH)
        assert resp.status_code == 404


# --- the upload reads the pack as a stream (issue #3365) --------------------
#
# The upload reads the part where the request spooled it, a chunk at a time, to
# validate it, repack it when its pack.mcmeta is not at the root, hash it and
# store it. It used to read the whole part into memory first, then each entry
# whole, then the repacked pack whole. The pack wraps everything in a folder, so
# it is repacked, and stores random bytes, so it is as large as what it holds.

_STREAMED_BYTES = 48 * 1024 * 1024
# The most the upload may hold at once: a few of its 1 MiB reads, the zip
# readers' and writer's buffers, and the multipart parser's own buffer.
_STREAMED_PEAK = 12 * 1024 * 1024


class _DiskPackStore(FakeResourcePackStore):
    """A pack store that writes each pack to disk a chunk at a time, as the object
    adapter uploads it in parts, and keeps none of it in memory."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.stored: list[Path] = []

    async def put(
        self, pack_id: ResourcePackId, filename: str, stream: AsyncIterator[bytes]
    ) -> None:
        path = self.root / f"{pack_id.value}-{filename}"
        with path.open("wb") as out:
            async for chunk in stream:
                out.write(chunk)
        self.stored.append(path)


async def test_an_upload_is_validated_repacked_and_stored_from_its_spool(
    shared_app: FastAPI, body_credential: dict[str, str], tmp_path: Path
) -> None:
    uow = FakeUnitOfWork()
    store = _DiskPackStore(tmp_path)
    upload = UploadResourcePack(uow=uow, store=store, clock=FakeClock(_NOW))
    app = cast(FastAPI, _app())
    app.dependency_overrides[get_upload_resource_pack] = lambda: upload
    payload = tmp_path / "upload.zip"
    sound = random.randbytes(_STREAMED_BYTES)
    with zipfile.ZipFile(payload, "w") as pack:
        pack.writestr(
            "MyPack/pack.mcmeta", '{"pack": {"pack_format": 15, "description": "x"}}'
        )
        pack.writestr("MyPack/assets/minecraft/sounds/big.ogg", sound)
    headers, body = multipart_from(
        payload, filename="my-pack.zip", fields={"display_name": "My Pack"}
    )

    async with shared_app.router.lifespan_context(shared_app):
        result, peak = await traced_peak(
            _request(
                app,
                "POST",
                _UPLOAD_URL,
                body,
                headers={**headers, **body_credential},
            )
        )

    assert result.status == 201, result.body
    assert peak < _STREAMED_PEAK, peak
    [stored] = store.stored
    [row] = uow.resource_packs.packs.values()
    assert row.sha256_hash == hashlib.sha256(stored.read_bytes()).hexdigest()
    assert row.size_bytes == stored.stat().st_size
    with zipfile.ZipFile(stored) as served:
        assert served.namelist() == ["pack.mcmeta", "assets/minecraft/sounds/big.ogg"]
        assert served.read("assets/minecraft/sounds/big.ogg") == sound
