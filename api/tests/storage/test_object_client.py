"""Unit tests for the real aioboto3-backed S3 client (STORAGE.md Section 7.3).

The adapter's behaviour is proven against the in-memory stub elsewhere; this file
pins the thin error-translation seams in :mod:`...adapters.object_client` that the
stub cannot exercise (they live where the real client raises botocore errors). No
real cloud / moto: a minimal client double raises the exact ``ClientError`` shapes
the production code translates.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import socket
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import aiohttp
import pytest
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    IncompleteReadError,
    ReadTimeoutError,
    ResponseStreamingError,
)

from mc_server_dashboard_api.storage.adapters import object_client
from mc_server_dashboard_api.storage.adapters.object_client import (
    _Aioboto3S3Client,
    _iter_body,
    make_s3_client_factory,
)
from mc_server_dashboard_api.storage.adapters.object_store import (
    ConditionalPutUnsupportedError,
    ObjectStorage,
    S3Client,
    S3ClientFactory,
)
from mc_server_dashboard_api.storage.domain.errors import (
    NotFoundError,
    ObjectKeyUnencodableError,
    ObjectStoreUnavailableError,
    ObjectStoreUnreachableError,
    StorageError,
    StorageUnreachableError,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId,
    RelPath,
    ServerId,
)
from tests.storage.fake_s3 import FakeS3Client, FakeS3Store


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code}}, "AbortMultipartUpload")


class _PagesPaginator:
    """A botocore-paginator double yielding one page with a fixed key/value."""

    def __init__(self, page_key: str, items: list[dict[str, object]]) -> None:
        self._page_key = page_key
        self._items = items

    async def _pages(self) -> AsyncIterator[dict[str, object]]:
        yield {self._page_key: self._items}

    def paginate(self, **_kwargs: object) -> AsyncIterator[dict[str, object]]:
        return self._pages()


class _ListUploadsClient:
    """An aioboto3-client double serving ListMultipartUploads + ListParts pages.

    ``parts`` maps an upload id to its ListParts entries so the missing-``Initiated``
    path (SeaweedFS) can be exercised: the adapter falls back to the newest part's
    ``LastModified`` to age-gate the upload.
    """

    def __init__(
        self,
        uploads: list[dict[str, object]],
        parts: dict[str, list[dict[str, object]]] | None = None,
    ) -> None:
        self._uploads = uploads
        self._parts = parts or {}

    def get_paginator(self, name: str) -> _PagesPaginator:
        if name == "list_parts":
            # The double serves one upload at a time in these tests; return its parts.
            entries = next(iter(self._parts.values()), [])
            return _PagesPaginator("Parts", entries)
        return _PagesPaginator("Uploads", self._uploads)


class _RaisingPartsClient:
    """A double whose ListMultipartUploads omits ``Initiated`` and whose ListParts
    raises a set code, simulating the upload vanishing between the two calls."""

    def __init__(self, uploads: list[dict[str, object]], code: str) -> None:
        self._uploads = uploads
        self._code = code

    def get_paginator(self, name: str) -> _PagesPaginator | _RaisingPaginator:
        if name == "list_parts":
            return _RaisingPaginator(self._code)
        return _PagesPaginator("Uploads", self._uploads)


class _RaisingPaginator:
    """A paginator double that raises a ``ClientError`` when iterated."""

    def __init__(self, code: str) -> None:
        self._code = code

    async def _pages(self) -> AsyncIterator[dict[str, object]]:
        raise _client_error(self._code)
        yield {}  # unreachable; makes this an async generator

    def paginate(self, **_kwargs: object) -> AsyncIterator[dict[str, object]]:
        return self._pages()


class _RaisingAbortClient:
    """An aioboto3-client double whose ``abort_multipart_upload`` raises a set code."""

    def __init__(self, code: str) -> None:
        self._code = code
        self.calls = 0

    async def abort_multipart_upload(self, **_kwargs: object) -> None:
        self.calls += 1
        raise _client_error(self._code)


async def test_abort_multipart_upload_swallows_no_such_upload() -> None:
    # Real S3/MinIO raise NoSuchUpload for an already aborted/completed upload id,
    # but ``S3Client.abort_multipart_upload`` is idempotent. The real client must
    # translate NoSuchUpload to a no-op (mirroring the fake), so a complete-vs-abort
    # race in the sweep does not crash.
    raising = _RaisingAbortClient("NoSuchUpload")
    client = _Aioboto3S3Client(raising, "bucket")

    await client.abort_multipart_upload("jars/x.jar", "gone")

    assert raising.calls == 1


async def test_abort_multipart_upload_reraises_other_client_errors() -> None:
    # A real failure (e.g. AccessDenied) must NOT be swallowed: only NoSuchUpload is
    # the idempotent no-op.
    raising = _RaisingAbortClient("AccessDenied")
    client = _Aioboto3S3Client(raising, "bucket")

    with pytest.raises(ClientError):
        await client.abort_multipart_upload("jars/x.jar", "live")


class _UploadClient:
    """An aioboto3-client double for ``upload_multipart``: complete fails, and the
    cleanup abort raises a set code so the masking behaviour can be pinned."""

    def __init__(self, complete_error: ClientError, abort_code: str) -> None:
        self._complete_error = complete_error
        self._abort_code = abort_code
        self.abort_calls = 0

    async def create_multipart_upload(self, **_kwargs: object) -> dict[str, object]:
        return {"UploadId": "u"}

    async def upload_part(self, **_kwargs: object) -> dict[str, object]:
        return {"ETag": "etag"}

    async def complete_multipart_upload(self, **_kwargs: object) -> None:
        raise self._complete_error

    async def abort_multipart_upload(self, **_kwargs: object) -> None:
        self.abort_calls += 1
        raise _client_error(self._abort_code)


async def _one_part() -> AsyncIterator[bytes]:
    yield b"data"


async def test_upload_multipart_cleanup_abort_no_such_upload_surfaces() -> None:
    # Complete-vs-abort race: the original complete failure (e.g. a periodic sweep
    # aborted the upload, so complete returns NoSuchUpload) must surface — NOT be
    # masked by the cleanup abort's own NoSuchUpload. Routing cleanup through the
    # translated idempotent abort makes that abort a no-op, so the original error
    # wins. NoSuchUpload is not a backend fault, so it escapes as itself.
    complete_error = ClientError(
        {"Error": {"Code": "NoSuchUpload"}}, "CompleteMultipartUpload"
    )
    upload = _UploadClient(complete_error, "NoSuchUpload")
    client = _Aioboto3S3Client(upload, "bucket")

    with pytest.raises(ClientError) as excinfo:
        await client.upload_multipart("jars/x.jar", _one_part())

    assert excinfo.value is complete_error
    assert upload.abort_calls == 1


async def test_upload_multipart_cleanup_abort_other_error_does_not_mask() -> None:
    # If the cleanup abort fails with a DIFFERENT error (e.g. AccessDenied), the
    # original upload error must still win — the orphan upload is recoverable by the
    # sweep, masking the cause is not. The escaping type is the translated
    # ObjectStoreUnavailableError whose ``__cause__`` is the original
    # complete error, not the cleanup abort's AccessDenied.
    complete_error = _service_error("CompleteMultipartUpload", 500, "InternalError")
    upload = _UploadClient(complete_error, "AccessDenied")
    client = _Aioboto3S3Client(upload, "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.upload_multipart("jars/x.jar", _one_part())

    assert excinfo.value.__cause__ is complete_error
    assert upload.abort_calls == 1


class _UploadPartRaisingClient:
    """An upload_multipart double whose ``upload_part`` raises a set error.

    ``create_multipart_upload`` and the cleanup ``abort_multipart_upload`` succeed, so
    the error under test is exactly the ``UploadPart`` failure the adapter must
    translate."""

    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.abort_calls = 0

    async def create_multipart_upload(self, **_kwargs: object) -> dict[str, object]:
        return {"UploadId": "u"}

    async def upload_part(self, **_kwargs: object) -> dict[str, object]:
        raise self._error

    async def abort_multipart_upload(self, **_kwargs: object) -> None:
        self.abort_calls += 1


async def test_upload_multipart_translates_client_error_on_upload_part() -> None:
    # SeaweedFS can answer UploadPart with an HTTP 500 ``InternalError``. The raw
    # botocore ``ClientError`` must NOT cross the Storage Port
    # boundary (the object-store adapter's contract): it is translated to
    # ObjectStoreUnavailableError so upstream receives a typed, categorizable storage
    # error instead of an untranslated third-party exception. The original error is
    # preserved as the cause, and the orphan upload is cleaned up via the abort.
    error = _service_error("UploadPart", 500, "InternalError")
    upload = _UploadPartRaisingClient(error)
    client = _Aioboto3S3Client(upload, "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.upload_multipart("communities/k/backups/x.tar.gz", _one_part())

    assert excinfo.value.__cause__ is error
    assert upload.abort_calls == 1


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="http://store:8333"),
        ConnectTimeoutError(endpoint_url="http://store:8333"),
        ReadTimeoutError(endpoint_url="http://store:8333"),
    ],
)
async def test_upload_multipart_translates_transport_errors(
    error: BaseException,
) -> None:
    # A connection/timeout transport failure mid-upload is likewise a botocore type
    # that must not cross the boundary: it is translated to
    # ObjectStoreUnavailableError, preserving the transport error as the cause.
    upload = _UploadPartRaisingClient(error)
    client = _Aioboto3S3Client(upload, "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.upload_multipart("communities/k/backups/x.tar.gz", _one_part())

    assert excinfo.value.__cause__ is error


async def test_a_store_fault_is_logged_once_per_class(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    warned: dict[tuple[str, str, str], float] = {}
    monkeypatch.setattr(object_client, "_fault_warnings", warned)

    async def fail(error: BaseException, key: str) -> list[str]:
        caplog.clear()
        client = _Aioboto3S3Client(_UploadPartRaisingClient(error), "bucket")
        with pytest.raises(ObjectStoreUnavailableError):
            await client.upload_multipart(key, _one_part())
        return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]

    full = _service_error("UploadPart", 500, "InternalError")
    [line] = await fail(full, "a")
    assert "ClientError: An error occurred (InternalError)" in line
    assert "UploadPart" in line
    assert await fail(full, "b") == []

    # The message names the URL, and so the key: still one class.
    [line] = await fail(EndpointConnectionError(endpoint_url="http://store/a"), "a")
    assert "EndpointConnectionError" in line
    assert await fail(EndpointConnectionError(endpoint_url="http://store/b"), "b") == []

    for fault in warned:
        warned[fault] -= 30.0
    assert len(await fail(full, "a")) == 1


class _CreateRaisingClient:
    """A double whose ``create_multipart_upload`` raises — the upload never starts."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def create_multipart_upload(self, **_kwargs: object) -> dict[str, object]:
        raise self._error


async def test_upload_multipart_translates_client_error_on_create() -> None:
    # A backend failure initiating the multipart upload (CreateMultipartUpload) is
    # translated too; there is no upload id yet, so no cleanup abort.
    error = _service_error("CreateMultipartUpload", 500, "InternalError")
    client = _Aioboto3S3Client(_CreateRaisingClient(error), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.upload_multipart("communities/k/backups/x.tar.gz", _one_part())

    assert excinfo.value.__cause__ is error


async def test_list_multipart_uploads_reads_initiated_when_present() -> None:
    # The S3 ``Initiated`` timestamp drives the sweep's age threshold; when the
    # backend supplies it, it is read verbatim.
    initiated = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    client = _Aioboto3S3Client(
        _ListUploadsClient(
            [{"Key": "communities/k", "UploadId": "u", "Initiated": initiated}]
        ),
        "bucket",
    )

    uploads = await client.list_multipart_uploads("communities/")

    assert len(uploads) == 1
    assert uploads[0].initiated == initiated


async def test_list_multipart_uploads_ages_via_parts_when_initiated_missing() -> None:
    # SeaweedFS 4.33 returns ListMultipartUploads entries
    # WITHOUT the optional ``Initiated`` field but DOES return per-part
    # ``LastModified`` from ListParts. The adapter must age-gate the upload by the
    # NEWEST part's LastModified so an old crash-orphan is still reclaimed by the
    # sweep on SeaweedFS, rather than relying on an unenforced lifecycle rule.
    older = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    newest = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
    client = _Aioboto3S3Client(
        _ListUploadsClient(
            [{"Key": "communities/k", "UploadId": "u"}],
            parts={
                "u": [
                    {"PartNumber": 1, "LastModified": older},
                    {"PartNumber": 2, "LastModified": newest},
                ]
            },
        ),
        "bucket",
    )

    uploads = await client.list_multipart_uploads("communities/")

    assert len(uploads) == 1
    assert uploads[0].initiated == newest


async def test_list_multipart_uploads_zero_parts_no_initiated_treated_as_now() -> None:
    # The conservative edge: a just-initiated SeaweedFS upload with ZERO parts has no
    # ``Initiated`` AND no part ``LastModified`` to read. It is treated as "now" so
    # the sweep's age guard never aborts a possibly-live just-started upload. This
    # leaves a documented residual micro-gap (a crash before the first UploadPart is
    # not reclaimed by the sweep; ``weed shell s3.clean.uploads`` is the backstop).
    before = dt.datetime.now(dt.UTC)
    client = _Aioboto3S3Client(
        _ListUploadsClient(
            [{"Key": "communities/k", "UploadId": "u"}], parts={"u": []}
        ),
        "bucket",
    )

    uploads = await client.list_multipart_uploads("communities/")

    assert len(uploads) == 1
    assert uploads[0].initiated.tzinfo is not None
    assert uploads[0].initiated >= before


async def test_list_multipart_uploads_survives_parts_no_such_upload_race() -> None:
    # Defense-in-depth: an upload listed by ListMultipartUploads can complete or abort
    # before the missing-``Initiated`` fallback issues ListParts, on which real S3
    # raises NoSuchUpload. That must NOT crash the startup sweep — the vanished upload
    # is treated as "now" (never aborted this sweep) rather than letting the error
    # propagate, mirroring abort's idempotent NoSuchUpload handling.
    before = dt.datetime.now(dt.UTC)
    client = _Aioboto3S3Client(
        _RaisingPartsClient(
            [{"Key": "communities/k", "UploadId": "u"}], "NoSuchUpload"
        ),
        "bucket",
    )

    uploads = await client.list_multipart_uploads("communities/")

    assert len(uploads) == 1
    assert uploads[0].initiated >= before


class _RaisingObjectClient:
    """A client double whose get_object/head_object raise a set code."""

    def __init__(self, code: str) -> None:
        self._code = code

    async def get_object(self, **_kwargs: object) -> dict[str, object]:
        raise _client_error(self._code)

    async def head_object(self, **_kwargs: object) -> dict[str, object]:
        raise _client_error(self._code)


class _RaisingListClient:
    """A client double whose listings raise a set code (paginators on iteration)."""

    def __init__(self, code: str) -> None:
        self._code = code

    def get_paginator(self, _name: str) -> _RaisingPaginator:
        return _RaisingPaginator(self._code)

    async def list_objects_v2(self, **_kwargs: object) -> dict[str, object]:
        raise _client_error(self._code)


# SeaweedFS auto-creates the bucket on first WRITE, so on a fresh deployment every
# READ raises NoSuchBucket before any bucket exists. Empirically (SeaweedFS 4.33):
# ListObjectsV2 / GetObject / ListMultipartUploads / ListParts all surface
# ``NoSuchBucket``; HeadObject surfaces a bare ``404`` (already handled). The read
# paths must treat NoSuchBucket as empty/not-found so the startup sweep — and the
# FastAPI lifespan — boot against a bucketless store, while other errors still raise.


async def test_get_object_no_such_bucket_raises_not_found() -> None:
    client = _Aioboto3S3Client(_RaisingObjectClient("NoSuchBucket"), "bucket")

    with pytest.raises(NotFoundError):
        await client.get_object("communities/k")


async def test_get_object_other_error_reraises() -> None:
    client = _Aioboto3S3Client(_RaisingObjectClient("AccessDenied"), "bucket")

    with pytest.raises(ClientError):
        await client.get_object("communities/k")


async def test_head_object_no_such_bucket_returns_none() -> None:
    client = _Aioboto3S3Client(_RaisingObjectClient("NoSuchBucket"), "bucket")

    assert await client.head_object("communities/k") is None


async def test_list_objects_no_such_bucket_returns_empty() -> None:
    client = _Aioboto3S3Client(_RaisingListClient("NoSuchBucket"), "bucket")

    assert await client.list_objects("communities/") == []


async def test_list_objects_other_error_reraises() -> None:
    client = _Aioboto3S3Client(_RaisingListClient("AccessDenied"), "bucket")

    with pytest.raises(ClientError):
        await client.list_objects("communities/")


async def test_first_key_no_such_bucket_is_none() -> None:
    client = _Aioboto3S3Client(_RaisingListClient("NoSuchBucket"), "bucket")

    assert await client.first_key("communities/") is None


async def test_first_key_other_error_reraises() -> None:
    client = _Aioboto3S3Client(_RaisingListClient("AccessDenied"), "bucket")

    with pytest.raises(ClientError):
        await client.first_key("communities/")


class _PagesClient:
    """A client double answering ``list_objects_v2`` with set pages; records calls."""

    def __init__(self, pages: list[dict[str, object]]) -> None:
        self._pages = pages
        self.calls: list[dict[str, object]] = []

    async def list_objects_v2(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(kwargs)
        return self._pages[len(self.calls) - 1]


async def test_first_key_reads_one_default_size_page_and_stops_at_a_key() -> None:
    # The store's own page size, not a one-key window: a store that spends a small
    # window on emptied directories reports none of the keys behind them (SeaweedFS
    # 4.33).
    double = _PagesClient(
        [
            {
                "Contents": [{"Key": "jars/a.jar"}, {"Key": "jars/b.jar"}],
                "IsTruncated": True,
                "NextContinuationToken": "t1",
            }
        ]
    )
    client = _Aioboto3S3Client(double, "bucket")

    assert await client.first_key("jars/") == "jars/a.jar"
    assert double.calls == [{"Bucket": "bucket", "Prefix": "jars/"}]


async def test_first_key_follows_a_truncated_page_that_holds_no_key() -> None:
    # A truncated page without keys proves nothing: the next one may hold one.
    double = _PagesClient(
        [
            {"KeyCount": 0, "IsTruncated": True, "NextContinuationToken": "t1"},
            {"KeyCount": 0, "IsTruncated": True, "NextContinuationToken": "t2"},
            {"Contents": [{"Key": "jars/z.jar"}], "IsTruncated": False},
        ]
    )
    client = _Aioboto3S3Client(double, "bucket")

    assert await client.first_key("jars/", start_after="jars/a") == "jars/z.jar"
    assert double.calls == [
        {"Bucket": "bucket", "Prefix": "jars/", "StartAfter": "jars/a"},
        {"Bucket": "bucket", "Prefix": "jars/", "ContinuationToken": "t1"},
        {"Bucket": "bucket", "Prefix": "jars/", "ContinuationToken": "t2"},
    ]


async def test_first_key_is_none_only_on_the_final_page() -> None:
    double = _PagesClient(
        [
            {"KeyCount": 0, "IsTruncated": True, "NextContinuationToken": "t1"},
            {"KeyCount": 0, "IsTruncated": False},
        ]
    )
    client = _Aioboto3S3Client(double, "bucket")

    assert await client.first_key("jars/") is None
    assert len(double.calls) == 2


class _ThreePageBucketClient:
    """A client double over a bucket three listing pages long.

    Records every ListObjectsV2 request it serves, made directly or as one page
    of a paginator, so a test counts what a call costs the store.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []

    def _serve(self, request: dict[str, object]) -> dict[str, object]:
        self.requests.append(request)
        n = len(self.requests)
        page: dict[str, object] = {
            "Contents": [
                {
                    "Key": f"jars/{n}.jar",
                    "Size": 1,
                    "LastModified": dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                }
            ],
            "IsTruncated": n < 3,
        }
        if n < 3:
            page["NextContinuationToken"] = f"t{n}"
        return page

    async def list_objects_v2(self, **kwargs: object) -> dict[str, object]:
        return self._serve(kwargs)

    def get_paginator(self, _name: str) -> _ThreePagePaginator:
        return _ThreePagePaginator(self)


class _ThreePagePaginator:
    def __init__(self, client: _ThreePageBucketClient) -> None:
        self._client = client

    async def _pages(
        self, request: dict[str, object]
    ) -> AsyncIterator[dict[str, object]]:
        while True:
            page = self._client._serve(request)
            yield page
            if not page["IsTruncated"]:
                return
            request = {**request, "ContinuationToken": page["NextContinuationToken"]}

    def paginate(self, **kwargs: object) -> AsyncIterator[dict[str, object]]:
        return self._pages(kwargs)


async def test_a_failed_folder_probe_leaves_none_running() -> None:
    # The caller closes the client on the way out.
    running = 0

    class _Client:
        def get_paginator(self, _name: str) -> _Client:
            return self

        async def paginate(self, **_kwargs: object) -> AsyncIterator[dict[str, object]]:
            yield {"CommonPrefixes": [{"Prefix": f"p/{i}/"} for i in range(3)]}

        async def list_objects_v2(self, **kwargs: object) -> dict[str, object]:
            nonlocal running
            running += 1
            try:
                await asyncio.sleep(0)
                if kwargs["Prefix"] == "p/0/":
                    raise _client_error("AccessDenied")
                await asyncio.Event().wait()
            finally:
                running -= 1
            return {}

    with pytest.raises(ClientError):
        await _Aioboto3S3Client(_Client(), "bucket").list_level("p/")

    assert running == 0


async def test_check_reachable_makes_one_bounded_request() -> None:
    # The boot probe asks only whether the store answers: one request, not one per
    # page of the bucket.
    double = _ThreePageBucketClient()

    @asynccontextmanager
    async def factory() -> AsyncIterator[S3Client]:
        yield _Aioboto3S3Client(double, "mcsdata")

    await ObjectStorage(factory).check_reachable(
        endpoint="http://seaweedfs:8333", bucket="mcsdata"
    )

    assert double.requests == [{"Bucket": "mcsdata", "MaxKeys": 1}]


async def test_list_multipart_uploads_no_such_bucket_returns_empty() -> None:
    client = _Aioboto3S3Client(_RaisingListClient("NoSuchBucket"), "bucket")

    assert await client.list_multipart_uploads("communities/") == []


async def test_effective_initiated_survives_parts_no_such_bucket_race() -> None:
    # Defense-in-depth uniformity: if the bucket vanishes between the
    # ListMultipartUploads that listed an upload and the missing-``Initiated`` fallback
    # ListParts, NoSuchBucket must be treated as "now" (never aborted this sweep)
    # rather than crashing the sweep — mirroring the NoSuchUpload race handling.
    before = dt.datetime.now(dt.UTC)
    client = _Aioboto3S3Client(
        _RaisingPartsClient(
            [{"Key": "communities/k", "UploadId": "u"}], "NoSuchBucket"
        ),
        "bucket",
    )

    uploads = await client.list_multipart_uploads("communities/")

    assert len(uploads) == 1
    assert uploads[0].initiated >= before


class _CopyRaisingClient:
    """An aioboto3-client double whose ``copy_object`` raises a ClientError."""

    def __init__(self, code: str) -> None:
        self._code = code

    async def copy_object(self, **_kwargs: object) -> None:
        raise ClientError({"Error": {"Code": self._code}}, "CopyObject")


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
async def test_copy_object_translates_not_found(code: str) -> None:
    """copy_object must translate the same error codes as get_object."""

    client = _Aioboto3S3Client(_CopyRaisingClient(code), "bucket")
    with pytest.raises(NotFoundError):
        await client.copy_object("src/key", "dst/key")


# These drive REAL botocore errors through ``_Aioboto3S3Client``. The seam tests one
# layer up fake an already-typed error on an ``FsStorage`` subclass, which is exactly
# why they cannot catch a regression here.
#
# Only a 5xx or a transport failure is an outage: a bare ``ClientError`` would sweep
# in a 403 ``AccessDenied``, a standing misconfiguration that must stay loud rather
# than read as "retry". The writes apply the same rule.


def _service_error(operation: str, status: int, code: str) -> ClientError:
    """A ``ClientError`` shaped like a real botocore service error.

    botocore populates ``ResponseMetadata.HTTPStatusCode`` from the response it
    parsed; the read paths key on it to tell a backend fault from a refusal.
    """

    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
        operation,
    )


class _RaisingErrorPaginator:
    """A paginator double that raises a set error when iterated."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def _pages(self) -> AsyncIterator[dict[str, object]]:
        raise self._error
        yield {}  # unreachable; makes this an async generator

    def paginate(self, **_kwargs: object) -> AsyncIterator[dict[str, object]]:
        return self._pages()


class _RaisingReadClient:
    """A client double whose read operations all raise a set error."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def get_object(self, **_kwargs: object) -> dict[str, object]:
        raise self._error

    async def head_object(self, **_kwargs: object) -> dict[str, object]:
        raise self._error

    async def copy_object(self, **_kwargs: object) -> None:
        raise self._error

    def get_paginator(self, _name: str) -> _RaisingErrorPaginator:
        return _RaisingErrorPaginator(self._error)

    async def list_objects_v2(self, **_kwargs: object) -> dict[str, object]:
        raise self._error


# The read operations that reach the store before a response body starts, each
# with the call shape its test needs.
_READ_CALLS: dict[str, Callable[[_Aioboto3S3Client], Awaitable[object]]] = {
    "get_object": lambda c: c.get_object("communities/k"),
    "head_object": lambda c: c.head_object("communities/k"),
    "copy_object": lambda c: c.copy_object("src/k", "dst/k"),
    "list_objects": lambda c: c.list_objects("communities/"),
    "first_key": lambda c: c.first_key("communities/"),
}


@pytest.mark.parametrize("operation", sorted(_READ_CALLS))
async def test_read_translates_backend_5xx(operation: str) -> None:
    # The store answered, but with a fault of its own (the SeaweedFS HTTP 500
    # ``InternalError`` shape). That is the transient condition the edge reports as
    # 503, so it must not cross the Port as a raw botocore type.
    error = _service_error("GetObject", 500, "InternalError")
    client = _Aioboto3S3Client(_RaisingReadClient(error), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await _READ_CALLS[operation](client)

    assert excinfo.value.__cause__ is error
    # The store answered, so it is reachable: not the narrower type.
    assert not isinstance(excinfo.value, StorageUnreachableError)


@pytest.mark.parametrize("operation", sorted(_READ_CALLS))
@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="http://store:8333"),
        ConnectTimeoutError(endpoint_url="http://store:8333"),
        ReadTimeoutError(endpoint_url="http://store:8333"),
    ],
)
async def test_read_translates_transport_errors(
    operation: str, error: BaseException
) -> None:
    # The request never got a usable response back — connection refused, or a
    # connect/read timeout at request initiation. Same verdict, in its narrower
    # form: the store gave no answer at all.
    client = _Aioboto3S3Client(_RaisingReadClient(error), "bucket")

    with pytest.raises(ObjectStoreUnreachableError) as excinfo:
        await _READ_CALLS[operation](client)

    assert excinfo.value.__cause__ is error
    assert isinstance(excinfo.value, StorageUnreachableError)


@pytest.mark.parametrize("operation", sorted(_READ_CALLS))
async def test_read_reraises_non_transient_refusal(operation: str) -> None:
    # A ``ClientError`` carrying real semantics must keep
    # them. A 403 ``AccessDenied`` is a standing credential/policy misconfiguration —
    # retrying it never succeeds, so classifying it as a backend outage would both
    # mislead the operator and tell every client to retry forever.
    error = _service_error("GetObject", 403, "AccessDenied")
    client = _Aioboto3S3Client(_RaisingReadClient(error), "bucket")

    with pytest.raises(ClientError):
        await _READ_CALLS[operation](client)


# put_object / delete_object are single-object writes (no multipart abort to run),
# so they are simpler than upload_multipart but carry the same Storage Port contract:
# a botocore transport/backend failure must not cross the boundary as a raw type, so
# it is translated to ObjectStoreUnavailableError with the original as the ``__cause__``
# -- mirroring the upload_multipart translation. A botocore *usage* error is
# deliberately NOT caught (it is not in ``_TRANSPORT_FAILURE_ERRORS``).


class _RaisingWriteClient:
    """A client double whose put_object/create_multipart_upload/delete_object
    raise a set error."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def put_object(self, **_kwargs: object) -> None:
        raise self._error

    async def create_multipart_upload(self, **_kwargs: object) -> None:
        raise self._error

    async def delete_object(self, **_kwargs: object) -> None:
        raise self._error


async def test_put_object_translates_client_error() -> None:
    # A backend service failure on PutObject (e.g. a SeaweedFS HTTP 500) must not cross
    # the Storage Port as a raw botocore type; it is translated.
    error = _service_error("PutObject", 500, "InternalError")
    client = _Aioboto3S3Client(_RaisingWriteClient(error), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.put_object("communities/k/x", b"data")

    assert excinfo.value.__cause__ is error


async def test_delete_object_translates_client_error() -> None:
    # A backend service failure on DeleteObject is translated too.
    # The store answered, so it is reachable: a GC pass skips this one key and
    # goes on, rather than ending.
    error = _service_error("DeleteObject", 500, "InternalError")
    client = _Aioboto3S3Client(_RaisingWriteClient(error), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.delete_object("communities/k/x")

    assert excinfo.value.__cause__ is error
    assert not isinstance(excinfo.value, StorageUnreachableError)


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="http://store:8333"),
        ConnectTimeoutError(endpoint_url="http://store:8333"),
        ReadTimeoutError(endpoint_url="http://store:8333"),
    ],
)
async def test_put_object_translates_transport_errors(error: BaseException) -> None:
    # A connection/timeout transport failure on PutObject is a botocore type that must
    # not cross the boundary; it is translated with the error as cause.
    client = _Aioboto3S3Client(_RaisingWriteClient(error), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.put_object("communities/k/x", b"data")

    assert excinfo.value.__cause__ is error


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="http://store:8333"),
        ConnectTimeoutError(endpoint_url="http://store:8333"),
        ReadTimeoutError(endpoint_url="http://store:8333"),
    ],
)
async def test_delete_object_translates_transport_errors(error: BaseException) -> None:
    # A connection/timeout transport failure on DeleteObject is likewise translated,
    # preserving the transport error as the cause. The store gave
    # no answer at all, so it is the narrower type a GC pass ends on.
    client = _Aioboto3S3Client(_RaisingWriteClient(error), "bucket")

    with pytest.raises(ObjectStoreUnreachableError) as excinfo:
        await client.delete_object("communities/k/x")

    assert excinfo.value.__cause__ is error
    assert isinstance(excinfo.value, StorageUnreachableError)


@pytest.mark.parametrize(
    "error",
    [
        _service_error("DeleteObject", 500, "InternalError"),
        EndpointConnectionError(endpoint_url="http://store:8333"),
    ],
)
async def test_delete_object_failure_names_its_key_escaped(
    error: BaseException,
) -> None:
    # A GC pass logs a failed delete with this error in its traceback, and a key
    # stored before the resource-pack upload refused control characters may carry
    # them: raw, its newline would start a line of its own.
    key = "resource-packs/p/x\nINFO forged\x1b[2J.zip"
    client = _Aioboto3S3Client(_RaisingWriteClient(error), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.delete_object(key)

    assert repr(key) in str(excinfo.value)


_WRITE_CALLS: dict[str, Callable[[_Aioboto3S3Client], Awaitable[object]]] = {
    "put_object": lambda c: c.put_object("communities/k/x", b"data"),
    "put_object_if_absent": lambda c: c.put_object_if_absent(
        "communities/k/x", b"data"
    ),
    "upload_multipart": lambda c: c.upload_multipart("communities/k/x", _one_part()),
    "delete_object": lambda c: c.delete_object("communities/k/x"),
}


@pytest.mark.parametrize("operation", sorted(_WRITE_CALLS))
async def test_write_keeps_a_refusal_and_translates_a_backend_fault(
    operation: str,
) -> None:
    # The read paths' rule holds on the writes too (STORAGE.md
    # Section 3 "Outages"). A 403 ``AccessDenied`` is a standing credential or
    # policy fault: it stays the raw error, which the API answers 500, because
    # a 503 would invite a retry that never succeeds. A 5xx is the store's own
    # fault, the outage a retry may clear.
    denied = _service_error("PutObject", 403, "AccessDenied")
    client = _Aioboto3S3Client(_RaisingWriteClient(denied), "bucket")

    with pytest.raises(ClientError) as refused:
        await _WRITE_CALLS[operation](client)

    assert refused.value is denied

    fault = _service_error("PutObject", 503, "ServiceUnavailable")
    client = _Aioboto3S3Client(_RaisingWriteClient(fault), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as failed:
        await _WRITE_CALLS[operation](client)

    assert failed.value.__cause__ is fault
    assert not isinstance(failed.value, StorageUnreachableError)


class _RaisingKeyedCallsClient:
    """A client double whose every call on one key raises a set error."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def get_object(self, **_kwargs: object) -> None:
        raise self._error

    async def head_object(self, **_kwargs: object) -> None:
        raise self._error

    async def copy_object(self, **_kwargs: object) -> None:
        raise self._error

    async def put_object(self, **_kwargs: object) -> None:
        raise self._error

    async def create_multipart_upload(self, **_kwargs: object) -> None:
        raise self._error


async def _get(client: _Aioboto3S3Client, key: str) -> None:
    await client.get_object(key)


async def _head(client: _Aioboto3S3Client, key: str) -> None:
    await client.head_object(key)


async def _copy(client: _Aioboto3S3Client, key: str) -> None:
    await client.copy_object(key, "communities/k/copy")


async def _put(client: _Aioboto3S3Client, key: str) -> None:
    await client.put_object(key, b"data")


async def _put_if_absent(client: _Aioboto3S3Client, key: str) -> None:
    await client.put_object_if_absent(key, b"data")


async def _upload(client: _Aioboto3S3Client, key: str) -> None:
    await client.upload_multipart(key, _one_part())


_FAULT = _service_error("Operation", 500, "InternalError")
_TRANSPORT = EndpointConnectionError(endpoint_url="http://store:8333")


@pytest.mark.parametrize(
    ("call", "error"),
    [
        pytest.param(_get, _client_error("NoSuchKey"), id="get-not-found"),
        pytest.param(_get, _FAULT, id="get-fault"),
        pytest.param(_get, _TRANSPORT, id="get-transport"),
        pytest.param(_head, _FAULT, id="head-fault"),
        pytest.param(_head, _TRANSPORT, id="head-transport"),
        pytest.param(_copy, _client_error("NoSuchKey"), id="copy-not-found"),
        pytest.param(_copy, _FAULT, id="copy-fault"),
        pytest.param(_put, _FAULT, id="put-fault"),
        pytest.param(_put_if_absent, _FAULT, id="put-if-absent-fault"),
        pytest.param(_put_if_absent, _TRANSPORT, id="put-if-absent-transport"),
        pytest.param(
            _put_if_absent, _client_error("NotImplemented"), id="put-if-absent-refused"
        ),
        pytest.param(_upload, _FAULT, id="upload-fault"),
    ],
)
async def test_a_failure_names_its_key_escaped(
    call: Callable[[_Aioboto3S3Client, str], Awaitable[None]], error: BaseException
) -> None:
    # The message reaches a log only in a traceback, which keeps its line breaks:
    # a raw newline in a key stored before the resource-pack upload refused
    # control characters would start a line of its own there.
    key = "resource-packs/p/x\nINFO forged\x1b[2J.zip"
    client = _Aioboto3S3Client(_RaisingKeyedCallsClient(error), "bucket")

    with pytest.raises((StorageError, ConditionalPutUnsupportedError)) as excinfo:
        await call(client, key)

    assert repr(key) in str(excinfo.value)


class _ConditionalPutClient:
    """A client double recording put_object kwargs, raising a set error if any."""

    def __init__(self, error: BaseException | None = None) -> None:
        self._error = error
        self.calls: list[dict[str, object]] = []

    async def put_object(self, **kwargs: object) -> None:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error


async def test_put_object_if_absent_sends_if_none_match() -> None:
    inner = _ConditionalPutClient()
    client = _Aioboto3S3Client(inner, "bucket")

    assert await client.put_object_if_absent("mcsd-owner.json", b"{}") is True

    assert inner.calls == [
        {
            "Bucket": "bucket",
            "Key": "mcsd-owner.json",
            "Body": b"{}",
            "IfNoneMatch": "*",
        }
    ]


async def test_put_object_if_absent_reports_an_existing_object() -> None:
    # S3 answers a failed If-None-Match with 412 PreconditionFailed.
    error = ClientError(
        {
            "Error": {"Code": "PreconditionFailed"},
            "ResponseMetadata": {"HTTPStatusCode": 412},
        },
        "PutObject",
    )
    client = _Aioboto3S3Client(_ConditionalPutClient(error), "bucket")

    assert await client.put_object_if_absent("mcsd-owner.json", b"{}") is False


@pytest.mark.parametrize("code", ["NotImplemented", "501"])
async def test_put_object_if_absent_flags_a_store_without_conditional_writes(
    code: str,
) -> None:
    error = ClientError({"Error": {"Code": code}}, "PutObject")
    client = _Aioboto3S3Client(_ConditionalPutClient(error), "bucket")

    with pytest.raises(ConditionalPutUnsupportedError):
        await client.put_object_if_absent("mcsd-owner.json", b"{}")


async def test_put_object_if_absent_translates_backend_failures() -> None:
    error = _service_error("PutObject", 500, "InternalError")
    client = _Aioboto3S3Client(_ConditionalPutClient(error), "bucket")

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await client.put_object_if_absent("mcsd-owner.json", b"{}")

    assert excinfo.value.__cause__ is error


async def test_factory_builds_client_with_settings_sourced_timeouts_and_retries() -> (
    None
):
    # The built client must carry the explicit, settings-sourced transport budget
    # rather than inheriting botocore's hidden defaults (60s connect/read + legacy
    # retries). Inspect the real client's resolved ``meta.config`` so the assertion
    # pins the EFFECTIVE values botocore will use — no network call is made (the
    # context manager only builds the client). ``retry_max_attempts`` is the TOTAL
    # attempt count: botocore normalizes the retries config to ``total_max_attempts``,
    # and this must equal the field verbatim (N means N attempts, not N + 1). This is
    # the assertion that catches the ``max_attempts`` vs ``total_max_attempts``
    # off-by-one.
    factory = make_s3_client_factory(
        endpoint="http://localhost:8333",
        bucket="bucket",
        access_key="ak",
        secret_key="sk",
        connect_timeout=7.0,
        read_timeout=42.0,
        retry_max_attempts=3,
    )
    async with factory() as s3:
        assert isinstance(s3, _Aioboto3S3Client)
        config = s3._client.meta.config
        assert config.connect_timeout == 7.0
        assert config.read_timeout == 42.0
        assert config.retries["mode"] == "standard"
        assert config.retries["total_max_attempts"] == 3


# The backup readability probe can only tell a store outage from damaged bytes if a
# body torn down mid-stream arrives as a typed storage outcome. These tests pin that
# against the shapes the REAL stack raises, verified end to end by
# ``test_short_body_over_a_real_socket_is_translated``: an enumeration of botocore's
# ``ClientError`` / ``ConnectionError`` /
# ``HTTPClientError`` catches NONE of the short-body shapes, because aiohttp's
# ``ClientPayloadError`` is a sibling of ``ClientConnectionError`` (so aiobotocore's
# ``StreamingBody.read`` never maps it) and botocore's ``IncompleteReadError`` is a
# bare ``BotoCoreError``.


class _RaisingBody:
    """An aiobotocore ``StreamingBody`` double whose ``read`` fails after one chunk."""

    def __init__(self, error: BaseException) -> None:
        self._error = error
        self._served = False
        self.closed = False

    async def read(self, _amt: int) -> bytes:
        if not self._served:
            self._served = True
            return b"payload"
        raise self._error

    def close(self) -> None:
        self.closed = True


async def _drain_body(body: _RaisingBody) -> int:
    return sum([len(chunk) async for chunk in _iter_body(body)])


@pytest.mark.parametrize(
    "error",
    [
        # What the real stack raises when a body ends short of its declared
        # Content-Length: aiohttp's parser raises ContentLengthError at feed_eof and
        # surfaces ClientPayloadError, which aiobotocore does not map.
        aiohttp.ClientPayloadError("Response payload is not completed"),
        # aiobotocore's own short-body signal, raised by _verify_content_length when
        # the stream reaches EOF having read fewer bytes than Content-Length declared.
        IncompleteReadError(actual_bytes=40000, expected_bytes=100000000),
        # A shape aiobotocore DOES map (a dropped connection).
        ResponseStreamingError(error="connection reset"),
    ],
    ids=["aiohttp-payload", "botocore-incomplete-read", "response-streaming"],
)
async def test_body_read_failure_is_translated(error: BaseException) -> None:
    body = _RaisingBody(error)

    with pytest.raises(ObjectStoreUnavailableError) as excinfo:
        await _drain_body(body)

    assert excinfo.value.__cause__ is error
    assert body.closed  # the body is still released on the failure path.


async def test_short_body_over_a_real_socket_is_translated() -> None:
    """End-to-end through the REAL aioboto3/aiobotocore/aiohttp stack: a server that
    declares a large ``Content-Length`` and tears the connection down partway through
    the body.

    It drives the actual client rather than a double, so it stays honest if
    aiobotocore's or aiohttp's exception taxonomy shifts under us.
    """

    declared = 100_000_000
    delivered = 40_000

    async def _handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        while True:  # drain the request headers
            line = await reader.readline()
            if line in (b"\r\n", b"", b"\n"):
                break
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/octet-stream\r\n"
            + f"Content-Length: {declared}\r\n".encode()
            + b"\r\n"
        )
        writer.write(b"\x1f\x8b" + b"A" * (delivered - 2))
        await writer.drain()
        writer.close()  # tear the body down well short of Content-Length

    server = await asyncio.start_server(_handler, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        factory = make_s3_client_factory(
            endpoint=f"http://127.0.0.1:{port}",
            bucket="bucket",
            access_key="ak",
            secret_key="sk",
            connect_timeout=5.0,
            read_timeout=30.0,
            retry_max_attempts=1,
        )
        read = 0
        with pytest.raises(ObjectStoreUnavailableError):
            async with factory() as client:
                async for chunk in await client.get_object("communities/k/x.tar.gz"):
                    read += len(chunk)
        # The bytes the store DID deliver reached the caller before the teardown —
        # that partial count is what the readability probe classifies on.
        assert read == delivered
    finally:
        server.close()
        await server.wait_closed()


# An upload to a store that takes the connection and then goes silent, or reads
# slowly. The real client runs one attempt with a budget of 1 s; 5 s leaves room
# for a loaded host, and a wait with no bound runs into it.
_SILENT_STORE_WAIT = 5.0
_MIB = 1024 * 1024

_CREATED = (
    b"<InitiateMultipartUploadResult><Bucket>bucket</Bucket><Key>k</Key>"
    b"<UploadId>u</UploadId></InitiateMultipartUploadResult>"
)


@asynccontextmanager
async def _silent_store(
    *, read: int = 0, pace: int = 0
) -> AsyncIterator[S3ClientFactory]:
    """A local S3 endpoint whose first PUT goes silent, and the real client for it.

    The PUT goes silent once its headers are in or, with ``read``, once the
    endpoint has taken that many bytes of its body. Its small receive buffer keeps
    the rest of a large body from vanishing into the kernel. Every other request,
    the multipart create and abort included, is answered as a store that took it.

    With ``pace``, the first PUT is answered too, but its body is read at that
    many bytes a second. Its last 4 MiB are read at once: the client's own send
    buffer, which Linux grows up to 4 MiB, may hold them after the client has
    written them, and the client's read timeout then runs.
    """

    released = asyncio.Event()
    silent = 0 if pace else 1
    paced = 1 if pace else 0

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal silent, paced
        try:
            while request := await reader.readline():
                method, target, _ = request.decode().split(" ", 2)
                headers: dict[str, str] = {}
                while (line := await reader.readline()) not in (b"\r\n", b""):
                    name, _, value = line.decode().partition(":")
                    headers[name.lower()] = value.strip()
                goes_silent = method == "PUT" and silent > 0
                if "expect" in headers and (read or not goes_silent):
                    writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                if goes_silent:
                    silent -= 1
                    await reader.readexactly(read)
                    await released.wait()
                    return
                length = int(headers.get("content-length", 0))
                if method == "PUT" and paced > 0:
                    paced -= 1
                    while length > 4 * _MIB:
                        step = min(64 * 1024, length - 4 * _MIB)
                        await reader.readexactly(step)
                        length -= step
                        await asyncio.sleep(step / pace)
                await reader.readexactly(length)
                body = _CREATED if target.endswith("?uploads") else b""
                writer.write(
                    b'HTTP/1.1 200 OK\r\nETag: "e"\r\n'
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    listener.bind(("127.0.0.1", 0))
    server = await asyncio.start_server(handle, sock=listener)
    try:
        yield make_s3_client_factory(
            endpoint=f"http://127.0.0.1:{listener.getsockname()[1]}",
            bucket="bucket",
            access_key="ak",
            secret_key="sk",
            connect_timeout=0.5,
            read_timeout=0.5,
            retry_max_attempts=1,
        )
    finally:
        released.set()
        server.close()
        await server.wait_closed()


async def test_a_put_to_a_store_gone_silent_fails_as_an_outage_in_its_budget() -> None:
    async with _silent_store() as factory, factory() as client:
        async with asyncio.timeout(_SILENT_STORE_WAIT):
            with pytest.raises(ObjectStoreUnavailableError) as failed:
                await client.put_object("communities/k/x", b"x" * 100)

    assert isinstance(failed.value.__cause__, ReadTimeoutError)


async def test_a_part_whose_store_goes_silent_mid_body_fails_in_its_budget() -> None:
    async def one_part() -> AsyncIterator[bytes]:
        yield b"z" * object_client._PART

    async with _silent_store(read=64 * 1024) as factory, factory() as client:
        async with asyncio.timeout(_SILENT_STORE_WAIT):
            with pytest.raises(ObjectStoreUnavailableError) as failed:
                await client.upload_multipart("communities/k/x", one_part())

    assert isinstance(failed.value.__cause__, ReadTimeoutError)


async def test_an_upload_the_store_reads_slowly_but_steadily_completes() -> None:
    # The store reads for 2.5 s, past the 1 s budget of the attempt, and does not
    # stop for long: a body that moves is not a silent store.
    async with _silent_store(pace=4 * _MIB) as factory, factory() as client:
        async with asyncio.timeout(2 * _SILENT_STORE_WAIT):
            await client.put_object("communities/k/x", b"x" * (14 * _MIB))


class _PutsOverHttp(FakeS3Client):
    """The in-memory store, each of whose PUTs is first sent over the real client."""

    def __init__(self, store: FakeS3Store, http: S3Client) -> None:
        super().__init__(store)
        self._http = http

    async def put_object(self, key: str, body: bytes) -> None:
        await self._http.put_object(key, body)
        await super().put_object(key, body)


async def test_a_save_after_one_whose_put_went_silent_works() -> None:
    store = FakeS3Store()
    community, server = CommunityId(uuid.uuid4()), ServerId(uuid.uuid4())
    path = RelPath("config/a.txt")

    async with _silent_store() as http:

        @asynccontextmanager
        async def factory() -> AsyncIterator[S3Client]:
            async with http() as client:
                yield _PutsOverHttp(store, client)

        storage = ObjectStorage(factory)
        async with asyncio.timeout(2 * _SILENT_STORE_WAIT):
            with pytest.raises(ObjectStoreUnavailableError):
                await storage.write_file(community, server, path, b"lost")
            await storage.write_file(community, server, path, b"saved")

    assert await storage.read_file(community, server, path) == b"saved"


_NOT_UTF8 = "communities/c/servers/s/snapshots/x/a\udcffb.dat"


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda c: c.get_object(_NOT_UTF8), id="get"),
        pytest.param(lambda c: c.head_object(_NOT_UTF8), id="head"),
        pytest.param(lambda c: c.put_object(_NOT_UTF8, b"x"), id="put"),
        pytest.param(
            lambda c: c.put_object_if_absent(_NOT_UTF8, b"x"), id="put-if-absent"
        ),
        pytest.param(lambda c: c.upload_multipart(_NOT_UTF8, _one_part()), id="upload"),
        pytest.param(lambda c: c.copy_object("communities/k/a", _NOT_UTF8), id="copy"),
        pytest.param(lambda c: c.delete_object(_NOT_UTF8), id="delete"),
        pytest.param(lambda c: c.list_objects(_NOT_UTF8), id="list"),
    ],
)
async def test_a_key_botocore_cannot_encode_is_named_not_an_outage(
    call: Callable[[S3Client], Awaitable[object]],
) -> None:
    # Real botocore raises UnicodeEncodeError while it builds the request, so
    # nothing reaches the endpoint, which has no listener: a request sent would
    # fail as unreachable instead.
    factory = make_s3_client_factory(
        endpoint="http://127.0.0.1:9",
        bucket="bucket",
        access_key="ak",
        secret_key="sk",
        connect_timeout=1.0,
        read_timeout=1.0,
        retry_max_attempts=1,
    )

    async with factory() as client:
        with pytest.raises(ObjectKeyUnencodableError) as excinfo:
            await call(client)

    assert isinstance(excinfo.value.__cause__, UnicodeEncodeError)
