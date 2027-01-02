"""The aioboto3-backed :class:`~.object_store.S3Client` (STORAGE.md Section 7.3).

The single module that imports the S3 client library, so the dependency stays at
the very edge: :class:`ObjectStorage` depends only on the narrow
:class:`~.object_store.S3Client` protocol and is exercised in tests against an
in-memory stub. ``aioboto3``/``aiobotocore``/``botocore`` ship no type stubs;
their imports are treated as untyped via the mypy override in ``pyproject.toml``
(the grpcio precedent).

A new aioboto3 client is opened per operation (one ``async with`` per Port call),
which is how :func:`make_s3_client_factory` returns a context manager: the session
is cheap and this keeps connection lifetime scoped to the call, matching the
adapter's per-operation ``client_factory()`` usage.
"""

from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Any

import aioboto3
import aiohttp
import botocore.exceptions
from aiobotocore.config import AioConfig
from aiobotocore.httpsession import AIOHTTPSession
from botocore.exceptions import ClientError

from mc_server_dashboard_api.storage.adapters.object_store import (
    ConditionalPutUnsupportedError,
    MultipartUploadsUnsupportedError,
    S3Client,
    S3ClientFactory,
    S3MultipartUpload,
    S3Object,
)
from mc_server_dashboard_api.storage.domain.errors import (
    NotFoundError,
    ObjectKeyUnencodableError,
    ObjectStoreUnavailableError,
    ObjectStoreUnreachableError,
)

_logger = logging.getLogger(__name__)

# A store that is down or full fails every operation until it recovers, so each
# class of failure is logged at WARNING at most once in this many seconds.
_FAULT_WARNING_INTERVAL_SECONDS = 30.0
_fault_warnings: dict[tuple[str, str, str], float] = {}

# Stream/multipart chunk size: 8 MiB respects the S3 5 MiB minimum for non-final
# multipart parts while keeping per-call memory bounded.
_PART = 8 * 1024 * 1024

# How a folder listing asks each folder in it for a key (``list_level``): this many keys
# a request, this many requests at once, and up to this many folders.
_FOLDER_PROBE_KEYS = 10
_FOLDER_PROBE_CONCURRENCY = 8
_MAX_FOLDER_PROBES = 100

# The transport failures: the request never got a usable HTTP response back
# (connection refused, connect/read timeout, connection closed). ``ConnectionError``
# is botocore's own base for ``EndpointConnectionError`` / ``ConnectTimeoutError``;
# ``HTTPClientError`` for ``ReadTimeoutError`` / ``ConnectionClosedError``. With a
# backend 5xx (:func:`_is_backend_fault`) they are the outage every path translates
# at this adapter boundary, so no raw ``botocore`` type
# crosses the Storage Port for one. A ``botocore`` *usage* error (bad params,
# missing credentials) is deliberately NOT included — that is a bug or
# misconfiguration to surface loudly, not a backend-availability condition.
#
# The reads, ``copy_object`` and ``delete_object`` raise
# :class:`ObjectStoreUnreachableError` for them: the store gave no answer at all,
# so a GC pass ends rather than skipping one key after another. The uploads raise
# the wider :class:`ObjectStoreUnavailableError`.
_TRANSPORT_FAILURE_ERRORS = (
    botocore.exceptions.ConnectionError,
    botocore.exceptions.HTTPClientError,
)


def _is_backend_fault(exc: ClientError) -> bool:
    """True when the store answered the request, but with a fault of its own.

    Keyed on the HTTP status botocore parsed off the response rather than on a list
    of error-code names: a 5xx is the store telling us it broke, whatever it chose to
    call it. That is exactly the transient, retry-worthy condition, and
    it does not drift the way a name tuple does — the failure ``_iter_body`` documents
    at length. A response botocore could not attribute a status to is treated as NOT
    a backend fault, so an unrecognized shape stays loud instead of silently reading
    as "retry".
    """

    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return isinstance(status, int) and status >= 500


def _log_fault(exc: Exception) -> None:
    """Log what the store answered, or how it failed to.

    The error the caller gets names only our operation and key, and a route
    answers it with a bare 503, so this line is where an operator reads the cause.
    A failure's class is its type and, for an answer, its S3 error code and
    operation: a message can name a key, and would be a class for each.
    """

    code = operation = ""
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code"))
        operation = exc.operation_name
    fault = (type(exc).__name__, code, operation)
    now = time.monotonic()
    last = _fault_warnings.get(fault)
    if last is not None and now - last < _FAULT_WARNING_INTERVAL_SECONDS:
        return
    _fault_warnings[fault] = now
    _logger.warning(
        "object store unavailable (%s: %s): failures of this class are not logged "
        "again for %g s",
        type(exc).__name__,
        str(exc).partition("\n")[0],
        _FAULT_WARNING_INTERVAL_SECONDS,
    )


def _unavailable(
    operation: str, key: str, exc: Exception
) -> ObjectStoreUnavailableError:
    """Log the store's fault and build the error for a caller to raise from it."""

    _log_fault(exc)
    return ObjectStoreUnavailableError(f"object store {operation} failed for {key!r}")


@contextmanager
def _translating_backend_faults(operation: str, key: str) -> Iterator[None]:
    """Translate a store outage into :class:`ObjectStoreUnavailableError`.

    Used by the reads, ``copy_object`` and ``delete_object``. Only a 5xx
    (:func:`_is_backend_fault`)
    or a transport failure is translated. A 403 ``AccessDenied`` or an
    ``InvalidAccessKeyId`` is a standing credential/policy misconfiguration that
    retrying never fixes. Reporting it as a transient backend outage would tell every
    client to retry forever and hide the real cause from the operator, so everything
    else propagates unchanged and keeps whatever semantics it carried. The uploads
    apply the same rule in their own handlers.

    Wraps the per-method handlers rather than replacing them: those run first and
    re-raise what they do not recognize, which lands here for classification.

    A key that is not UTF-8 is named too (:func:`_unencodable`).
    """

    try:
        yield
    except UnicodeEncodeError as exc:
        raise _unencodable(key) from exc
    except ClientError as exc:
        if _is_backend_fault(exc):
            raise _unavailable(operation, key, exc) from exc
        raise
    except _TRANSPORT_FAILURE_ERRORS as exc:
        _log_fault(exc)
        raise ObjectStoreUnreachableError(
            f"object store {operation} failed for {key!r}"
        ) from exc


def _unencodable(key: str) -> ObjectKeyUnencodableError:
    """The error for ``key`` when botocore cannot encode it.

    botocore encodes a key as UTF-8 while it builds the request, so a key holding
    a surrogate escape raises ``UnicodeEncodeError`` before anything is sent. No
    retry changes that, so it is named, not an outage.
    """

    return ObjectKeyUnencodableError(f"object key {key!r} is not UTF-8")


def _without_folder_keys(objs: list[S3Object]) -> list[S3Object]:
    return [obj for obj in objs if not obj.key.endswith("/")]


def _s3_object(entry: dict[str, Any]) -> S3Object:
    # S3 ``LastModified`` is a timezone-aware datetime (UTC); the JAR-pool GC safety
    # window reads it through S3Object.
    return S3Object(
        key=entry["Key"], size=entry["Size"], last_modified=entry["LastModified"]
    )


class _Aioboto3S3Client:
    """Implements :class:`S3Client` over one aioboto3 client and a fixed bucket.

    An error that names a key names it repr'd. Such an
    error reaches a log in a traceback, which keeps its line breaks, so in the
    ``text`` format a raw newline in a key would start a line of its own.
    """

    def __init__(self, client: Any, bucket: str) -> None:
        # ``client`` is an aioboto3 S3 client (untyped: aiobotocore ships no stubs,
        # handled by the pyproject mypy override). ``Any`` keeps the dynamic S3
        # method surface usable while the public methods below restore the types.
        self._client = client
        self._bucket = bucket

    async def get_object(
        self, key: str, byte_range: tuple[int, int] | None = None
    ) -> AsyncGenerator[bytes, None]:
        # An inclusive (first, last) pair is exactly the S3 ``Range`` spelling,
        # so a resumed download fetches only its tail.
        extra = (
            {}
            if byte_range is None
            else {"Range": f"bytes={byte_range[0]}-{byte_range[1]}"}
        )
        # A store that is down at request INITIATION must reach the caller as a typed
        # storage outcome, not a raw botocore type — the mid-body case
        # is already covered by ``_iter_body``.
        with _translating_backend_faults("get", key):
            try:
                resp = await self._client.get_object(
                    Bucket=self._bucket, Key=key, **extra
                )
            except ClientError as exc:
                if _is_not_found(exc) or _is_no_such_bucket(exc):
                    raise NotFoundError(f"object not found: {key!r}") from exc
                raise
        return _iter_body(resp["Body"])

    async def put_object(self, key: str, body: bytes) -> None:
        # Single-object write (no multipart abort to run): translate a backend 5xx
        # or a transport failure to a StorageError at this boundary,
        # mirroring upload_multipart. A refusal propagates unchanged, as on
        # the reads.
        try:
            await self._client.put_object(Bucket=self._bucket, Key=key, Body=body)
        except UnicodeEncodeError as exc:
            raise _unencodable(key) from exc
        except ClientError as exc:
            if not _is_backend_fault(exc):
                raise
            raise _unavailable("put", key, exc) from exc
        except _TRANSPORT_FAILURE_ERRORS as exc:
            raise _unavailable("put", key, exc) from exc

    async def put_object_if_absent(self, key: str, body: bytes) -> bool:
        # S3 conditional write: ``If-None-Match: *`` makes the store
        # refuse the PUT with 412 when the key exists, atomically, so of two racing
        # writers exactly one creates the object.
        try:
            await self._client.put_object(
                Bucket=self._bucket, Key=key, Body=body, IfNoneMatch="*"
            )
        except UnicodeEncodeError as exc:
            raise _unencodable(key) from exc
        except ClientError as exc:
            if _is_precondition_failed(exc):
                return False
            if _is_unsupported(exc):
                raise ConditionalPutUnsupportedError(
                    f"object store rejected a conditional put for {key!r}"
                ) from exc
            if not _is_backend_fault(exc):
                raise
            raise _unavailable("put", key, exc) from exc
        except _TRANSPORT_FAILURE_ERRORS as exc:
            raise _unavailable("put", key, exc) from exc
        return True

    async def upload_multipart(self, key: str, parts: AsyncIterator[bytes]) -> None:
        # Accumulate into >= _PART buffers so each uploaded part respects the S3
        # minimum, without ever holding the whole object: at most one part plus one
        # incoming chunk in memory.
        #
        # Translate a backend 5xx or a transport failure to a StorageError at this
        # boundary: create/upload_part/complete may raise a service
        # ``ClientError`` (e.g. the SeaweedFS 500 ``InternalError`` on ``UploadPart``)
        # or a connection/timeout error. A refusal propagates unchanged, as on the
        # reads. The wrap is OUTSIDE the abort-cleanup block so the
        # cleanup still runs first and the ORIGINAL failure is preserved as the
        # ``__cause__``; a non-botocore error from the ``parts`` source stream falls
        # through untranslated.
        try:
            try:
                created = await self._client.create_multipart_upload(
                    Bucket=self._bucket, Key=key
                )
            except UnicodeEncodeError as exc:
                raise _unencodable(key) from exc
            upload_id = created["UploadId"]
            completed: list[dict[str, object]] = []
            buffer = bytearray()
            part_number = 1
            try:
                async for chunk in parts:
                    buffer.extend(chunk)
                    if len(buffer) >= _PART:
                        completed.append(
                            await self._upload_part(key, upload_id, part_number, buffer)
                        )
                        part_number += 1
                        buffer = bytearray()
                if buffer or part_number == 1:
                    # Always upload at least one (possibly empty) part so an empty
                    # object completes rather than aborting on a zero-part upload.
                    completed.append(
                        await self._upload_part(key, upload_id, part_number, buffer)
                    )
                await self._client.complete_multipart_upload(
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": completed},
                )
            except BaseException:
                # Route cleanup through the translated, idempotent abort:
                # in a complete-vs-abort race the raw client would raise NoSuchUpload
                # and that raise would mask the ORIGINAL upload error. The translated
                # method turns NoSuchUpload into a no-op, so the original error
                # surfaces. Suppress any OTHER cleanup-abort failure too — losing the
                # orphan upload to a sweep is recoverable, but masking the original
                # error is not.
                with suppress(Exception):
                    await self.abort_multipart_upload(key, upload_id)
                raise
        except ClientError as exc:
            if not _is_backend_fault(exc):
                raise
            raise _unavailable("upload", key, exc) from exc
        except _TRANSPORT_FAILURE_ERRORS as exc:
            raise _unavailable("upload", key, exc) from exc

    async def _upload_part(
        self, key: str, upload_id: str, part_number: int, data: bytearray
    ) -> dict[str, object]:
        resp = await self._client.upload_part(
            Bucket=self._bucket,
            Key=key,
            UploadId=upload_id,
            PartNumber=part_number,
            Body=bytes(data),
        )
        return {"ETag": resp["ETag"], "PartNumber": part_number}

    async def head_object(self, key: str) -> int | None:
        # The size probe behind the backup download's declared Content-Length: an
        # outage here decides that route's status, so it must be typed.
        with _translating_backend_faults("head", key):
            try:
                resp = await self._client.head_object(Bucket=self._bucket, Key=key)
            except ClientError as exc:
                if _is_not_found(exc) or _is_no_such_bucket(exc):
                    return None
                raise
        size: int = resp["ContentLength"]
        return size

    async def copy_object(self, src_key: str, dst_key: str) -> None:
        with _translating_backend_faults("copy", src_key):
            try:
                await self._client.copy_object(
                    Bucket=self._bucket,
                    Key=dst_key,
                    CopySource={"Bucket": self._bucket, "Key": src_key},
                )
            except ClientError as exc:
                if _is_not_found(exc) or _is_no_such_bucket(exc):
                    raise NotFoundError(f"object not found: {src_key!r}") from exc
                raise

    async def delete_object(self, key: str) -> None:
        # Delete is idempotent at the store (a missing key is a success, not an error),
        # so there is no NotFoundError to preserve: translate only a backend 5xx or a
        # transport failure to a StorageError at this boundary, and let
        # a refusal propagate unchanged, as on the reads.
        #
        # The two halves stay apart: a store that answered, even with a
        # 5xx or a refusal, failed this key; one that gave no answer is unreachable.
        #
        # The key is repr'd: a GC pass logs this error in its traceback, and a
        # resource-pack key stored before the upload refused control characters
        # may carry them.
        with _translating_backend_faults("delete", key):
            await self._client.delete_object(Bucket=self._bucket, Key=key)

    async def list_objects(self, prefix: str) -> list[S3Object]:
        # A bucketless store reads as empty: SeaweedFS auto-creates the
        # bucket on first WRITE, so a fresh deployment's startup sweep lists before any
        # bucket exists and ListObjectsV2 raises NoSuchBucket. Treat that as an empty
        # listing — otherwise the sweep, and with it the FastAPI lifespan, crash-loops.
        #
        # An outage is NOT that case: the delete-server reclaim enumerates archive
        # refs through here, so a store that is down must be typed
        # rather than mistaken for a store that is merely empty.
        paginator = self._client.get_paginator("list_objects_v2")
        out: list[S3Object] = []
        with _translating_backend_faults("list", prefix):
            try:
                async for page in paginator.paginate(
                    Bucket=self._bucket, Prefix=prefix
                ):
                    out += [_s3_object(e) for e in page.get("Contents", [])]
            except ClientError as exc:
                if _is_no_such_bucket(exc):
                    return []
                raise
        return out

    async def list_level(self, prefix: str) -> list[S3Object]:
        # A bucketless store reads as empty and an outage is typed, as for
        # ``list_objects``.
        paginator = self._client.get_paginator("list_objects_v2")
        level: list[S3Object] = []
        folders: list[str] = []
        with _translating_backend_faults("list", prefix):
            try:
                async for page in paginator.paginate(
                    Bucket=self._bucket, Prefix=prefix, Delimiter="/"
                ):
                    level += [_s3_object(e) for e in page.get("Contents", [])]
                    folders += [e["Prefix"] for e in page.get("CommonPrefixes", [])]
            except ClientError as exc:
                if _is_no_such_bucket(exc):
                    return []
                raise
        # SeaweedFS lists a folder whose keys were all deleted too (seen on 4.57), so
        # each one is asked for a key. With many of them the plain scan is cheaper.
        if len(folders) > _MAX_FOLDER_PROBES:
            return _without_folder_keys(await self.list_objects(prefix))
        sem = asyncio.Semaphore(_FOLDER_PROBE_CONCURRENCY)

        async def probe(folder: str) -> S3Object | None:
            async with sem:
                return await self._first_object(folder)

        probes = [asyncio.create_task(probe(folder)) for folder in folders]
        try:
            found = await asyncio.gather(*probes)
        finally:
            # None goes on past a failed one: the caller closes the client then.
            for task in probes:
                task.cancel()
            await asyncio.gather(*probes, return_exceptions=True)
        return _without_folder_keys(level) + [obj for obj in found if obj is not None]

    async def _first_object(self, prefix: str) -> S3Object | None:
        """The lowest object below ``prefix``, a folder's own key left out. A small page
        mostly shows it, and can miss one behind deleted keys (:meth:`first_key`), so an
        empty one is not trusted."""

        entry = await self._first_entry(
            prefix, folder_keys=False, MaxKeys=_FOLDER_PROBE_KEYS
        )
        if entry is None:
            entry = await self._first_entry(prefix, folder_keys=False)
        return None if entry is None else _s3_object(entry)

    async def first_key(
        self, prefix: str, *, start_after: str | None = None
    ) -> str | None:
        # The store owner claim's probe. A page of the store's default
        # size, not a one-key window: SeaweedFS keeps the directories of deleted
        # keys, and 4.33 reads only MaxKeys + 2 entries of a directory, so a
        # one-key listing behind three emptied siblings came back empty although a
        # key followed. A truncated page without a key is followed too: it shows
        # nothing. A bucketless store holds nothing; an outage is
        # typed, as for ``list_objects``.
        limits: dict[str, Any] = (
            {} if start_after is None else {"StartAfter": start_after}
        )
        entry = await self._first_entry(prefix, **limits)
        if entry is None:
            return None
        key: str = entry["Key"]
        return key

    async def _first_entry(
        self, prefix: str, *, folder_keys: bool = True, **limits: Any
    ) -> dict[str, Any] | None:
        """The first ``Contents`` entry below ``prefix``, following the pages that show
        none. Without ``folder_keys``, a key that ends in ``/`` does not count."""

        request = {"Bucket": self._bucket, "Prefix": prefix, **limits}
        with _translating_backend_faults("list", prefix):
            try:
                while True:
                    page = await self._client.list_objects_v2(**request)
                    contents: list[dict[str, Any]] = page.get("Contents", [])
                    for entry in contents:
                        if folder_keys or not entry["Key"].endswith("/"):
                            return entry
                    if not page.get("IsTruncated"):
                        return None
                    request = {
                        "Bucket": self._bucket,
                        "Prefix": prefix,
                        "ContinuationToken": page["NextContinuationToken"],
                    }
            except ClientError as exc:
                if _is_no_such_bucket(exc):
                    return None
                raise

    async def ping(self) -> None:
        # The boot reachability probe: one ListObjectsV2 of at most
        # one key, whose contents are not read. The same operation as
        # ``list_objects``, so it fails the same way: a bucketless store answers
        # and an outage is typed. Not HeadBucket: a HEAD response has
        # no body, so its refusal names only a status (``403``), where a listing
        # names the cause (``InvalidAccessKeyId``, ``SignatureDoesNotMatch``).
        with _translating_backend_faults("list", ""):
            try:
                await self._client.list_objects_v2(Bucket=self._bucket, MaxKeys=1)
            except ClientError as exc:
                if not _is_no_such_bucket(exc):
                    raise

    async def list_multipart_uploads(self, prefix: str) -> list[S3MultipartUpload]:
        # Paginate ListMultipartUploads so a crash-leftover orphan upload is found
        # regardless of count. A backend without the operation (e.g. a
        # SeaweedFS build that lacks it) raises a ClientError the adapter degrades on,
        # so map the unsupported-operation codes to MultipartUploadsUnsupportedError.
        paginator = self._client.get_paginator("list_multipart_uploads")
        out: list[S3MultipartUpload] = []
        try:
            async for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
                for entry in page.get("Uploads", []):
                    key = entry["Key"]
                    upload_id = entry["UploadId"]
                    # ``Initiated`` is a timezone-aware datetime (UTC); the sweep's
                    # age threshold reads it through S3MultipartUpload. It is OPTIONAL
                    # in the S3 ListMultipartUploads response and SeaweedFS 4.33 omits
                    # it, so reading it unconditionally
                    # would crash the startup sweep. Real S3/MinIO supply it; when it
                    # is absent, derive an effective age from the upload's parts
                    # (below) so orphan reclamation stays LIVE on SeaweedFS rather
                    # than relying on an unenforced lifecycle rule.
                    initiated = entry.get("Initiated")
                    if initiated is None:
                        initiated = await self._effective_initiated(key, upload_id)
                    out.append(
                        S3MultipartUpload(
                            key=key, upload_id=upload_id, initiated=initiated
                        )
                    )
        except ClientError as exc:
            if _is_no_such_bucket(exc):
                # A bucketless store reads as empty: on a fresh
                # deployment the startup sweep runs before any write has created
                # the bucket, and SeaweedFS raises NoSuchBucket here. No bucket
                # means no in-progress uploads, so report an empty listing.
                return []
            if _is_unsupported(exc):
                raise MultipartUploadsUnsupportedError(
                    "object store rejected ListMultipartUploads"
                ) from exc
            raise
        return out

    async def _effective_initiated(self, key: str, upload_id: str) -> dt.datetime:
        # SeaweedFS omits ``Initiated`` from ListMultipartUploads but does return a
        # per-part ``LastModified`` from ListParts (verified against 4.33). Use the
        # NEWEST part's LastModified as the upload's effective initiation time so the
        # sweep's age guard aborts a genuine crash-orphan while never touching a still
        # actively-progressing upload (its newest part is recent).
        #
        # A just-initiated upload with ZERO parts has no LastModified to read; treat
        # that conservatively as "now" so it is never aborted. Residual micro-gap: an
        # upload that crashes after CreateMultipartUpload but before its first
        # UploadPart has no parts and no Initiated, so the sweep never reclaims it.
        # Such an entry holds no part bytes; ``weed shell s3.clean.uploads`` is the
        # SeaweedFS-native operator backstop for that case.
        paginator = self._client.get_paginator("list_parts")
        newest: dt.datetime | None = None
        try:
            async for page in paginator.paginate(
                Bucket=self._bucket, Key=key, UploadId=upload_id
            ):
                for part in page.get("Parts", []):
                    last_modified = part.get("LastModified")
                    if last_modified is not None and (
                        newest is None or last_modified > newest
                    ):
                        newest = last_modified
        except ClientError as exc:
            # The upload completed/aborted between ListMultipartUploads and this
            # ListParts: real S3 raises NoSuchUpload. The bucket itself could likewise
            # vanish (NoSuchBucket) in a degenerate race. Treat either as "now" so the
            # vanished upload is never aborted this sweep, rather than letting the
            # error crash the startup sweep — mirroring abort's idempotent handling.
            if _is_no_such_upload(exc) or _is_no_such_bucket(exc):
                return dt.datetime.now(dt.UTC)
            raise
        return newest if newest is not None else dt.datetime.now(dt.UTC)

    async def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        # Idempotent: real S3/MinIO raise NoSuchUpload for an already
        # aborted/completed upload id, but the :class:`S3Client` protocol documents
        # abort as idempotent. A complete-vs-abort race in the sweep would
        # otherwise crash here, so translate NoSuchUpload to a no-op — mirroring
        # the _is_not_found pattern above.
        try:
            await self._client.abort_multipart_upload(
                Bucket=self._bucket, Key=key, UploadId=upload_id
            )
        except ClientError as exc:
            if _is_no_such_upload(exc):
                return
            raise


def _is_not_found(exc: ClientError) -> bool:
    code = exc.response.get("Error", {}).get("Code")
    return code in ("404", "NoSuchKey", "NotFound")


def _is_no_such_bucket(exc: ClientError) -> bool:
    # A store whose bucket has never been written: SeaweedFS auto-creates
    # the bucket on first WRITE, so every READ against a fresh deployment raises
    # NoSuchBucket (verified against SeaweedFS 4.33 for ListObjectsV2, GetObject,
    # ListMultipartUploads, and ListParts; HeadObject surfaces a bare ``404``, already
    # matched by ``_is_not_found``). Reads treat it as empty/not-found so the startup
    # sweep — and the FastAPI lifespan — boot against a bucketless store.
    code = exc.response.get("Error", {}).get("Code")
    return code in ("NoSuchBucket",)


def _is_no_such_upload(exc: ClientError) -> bool:
    # An already aborted/completed multipart upload id: abort is a no-op in that
    # case, matching the :class:`S3Client` protocol's idempotent abort.
    code = exc.response.get("Error", {}).get("Code")
    return code in ("NoSuchUpload",)


def _is_precondition_failed(exc: ClientError) -> bool:
    # The conditional put's refusal: an object already exists.
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = exc.response.get("Error", {}).get("Code")
    return status == 412 or code in ("PreconditionFailed", "412")


def _is_unsupported(exc: ClientError) -> bool:
    # A store that lacks ListMultipartUploads rejects it with one of these codes;
    # the sweep degrades to the lifecycle-rule WARN rather than failing.
    code = exc.response.get("Error", {}).get("Code")
    return code in ("NotImplemented", "MethodNotAllowed", "501", "405")


async def _iter_body(body: Any) -> AsyncGenerator[bytes, None]:
    # aiobotocore's StreamingBody exposes an async ``read(n)``; read bounded chunks
    # so a large object never lands in memory whole.
    #
    # A body torn down PARTWAY through must reach the caller as a typed storage
    # outcome — that is what lets the backup readability probe tell a
    # store outage from damaged bytes instead of crashing the sweep on a raw
    # third-party type.
    #
    # This catches broadly ON PURPOSE. Enumerating the failure types is wrong: the
    # shapes a short body actually produces are spread across three libraries, and
    # the first two below are outside ``_TRANSPORT_FAILURE_ERRORS`` above.
    #
    #   * ``aiohttp.ClientPayloadError`` — a body cut short. aiohttp's
    #     parser hits ``ContentLengthError`` at ``feed_eof`` and surfaces this. It is
    #     a SIBLING of ``ClientConnectionError`` under ``aiohttp.ClientError``, and
    #     aiobotocore's ``StreamingBody.read`` maps only ``asyncio.TimeoutError`` and
    #     ``ClientConnectionError``, so it escapes aiobotocore entirely.
    #   * ``botocore.exceptions.IncompleteReadError`` — aiobotocore's own short-body
    #     signal from ``_verify_content_length``; a bare ``BotoCoreError``, not an
    #     ``HTTPClientError``.
    #   * ``botocore.exceptions.ResponseStreamingError`` / ``ReadTimeoutError`` — the
    #     dropped-connection and stalled-read shapes aiobotocore does map.
    #
    # That taxonomy spans two vendored dependencies and can drift, so
    # a name-based tuple is a standing bug: a miss here does not degrade the probe,
    # it disables it. Everything ``read`` raises means the same thing to us — the
    # store did not deliver the body — so it is translated. ``BaseException`` is
    # deliberately NOT caught: ``GeneratorExit`` (a consumer closing the stream early)
    # and ``CancelledError`` must pass through untouched.
    try:
        while True:
            chunk = await body.read(_PART)
            if not chunk:
                return
            yield chunk
    except Exception as exc:
        _log_fault(exc)
        raise ObjectStoreUnavailableError(f"object store read failed: {exc}") from exc
    finally:
        body.close()


# The deadline of the upload attempt running in this context, for the chunk
# callback of :class:`_UploadDeadlineSession` to push forward.
_upload_attempt: contextvars.ContextVar[asyncio.Timeout | None] = (
    contextvars.ContextVar("_upload_attempt", default=None)
)


class _UploadDeadlineSession(AIOHTTPSession):  # type: ignore[misc]  # untyped
    """aiobotocore's aiohttp session, with a bound on an upload the store stops taking.

    botocore sends PutObject and UploadPart, whose body is a file, with
    ``Expect: 100-continue``, the header this session keys on. aiohttp starts
    ``sock_read`` only once the whole body is written and has no write timeout,
    so it would wait with no bound for a ``100`` that never comes, or on a body
    the store stops reading. So such an attempt has ``connect_timeout +
    read_timeout`` until aiohttp reports the first chunk of its body, and as long
    again from each chunk reported. A store that stops answering or reading fails
    the attempt as a read timeout, which botocore retries like any other; one
    that keeps reading, however slowly, does not.

    aiohttp reports a chunk through the session's trace config, before it writes
    the chunk and once the previous one has drained. aiobotocore builds the
    session in ``_get_session``, so the trace config is added there. aiohttp runs
    the body writer in a task of its own, which copies the context, so the
    callback finds the attempt's deadline in ``_upload_attempt``.
    """

    def __init__(self, *args: Any, timeout: tuple[float, float], **kwargs: Any) -> None:
        super().__init__(*args, timeout=timeout, **kwargs)
        self._upload_deadline = sum(timeout)
        self._trace = aiohttp.TraceConfig()
        self._trace.on_request_chunk_sent.append(self._chunk_sent)
        self._trace.freeze()

    async def _chunk_sent(self, *_args: Any) -> None:
        deadline = _upload_attempt.get()
        if deadline is not None:
            # The writer task can report a chunk after its attempt has ended.
            with suppress(RuntimeError):
                deadline.reschedule(
                    asyncio.get_running_loop().time() + self._upload_deadline
                )

    async def _get_session(self, proxy_url: Any) -> Any:
        session = await super()._get_session(proxy_url)
        if self._trace not in session.trace_configs:
            session.trace_configs.append(self._trace)
        return session

    async def send(self, request: Any) -> Any:
        if "Expect" not in request.headers:
            return await super().send(request)
        try:
            async with asyncio.timeout(self._upload_deadline) as deadline:
                token = _upload_attempt.set(deadline)
                try:
                    return await super().send(request)
                finally:
                    _upload_attempt.reset(token)
        except TimeoutError as exc:
            raise botocore.exceptions.ReadTimeoutError(
                endpoint_url=request.url, error=exc
            ) from exc


def make_s3_client_factory(
    *,
    endpoint: str,
    bucket: str,
    access_key: str,
    secret_key: str,
    connect_timeout: float,
    read_timeout: float,
    retry_max_attempts: int,
) -> S3ClientFactory:
    """Build an :class:`S3ClientFactory` over an aioboto3 session.

    See STORAGE.md Section 7.3. Each returned context manager opens an S3 client
    against the configured S3-compatible endpoint and yields a bucket-scoped
    :class:`S3Client`.

    The client is built with an explicit :class:`AioConfig` so every
    object operation runs against an operator-sized budget rather than botocore's
    hidden defaults (60s connect/read + legacy retries): a stalled read or upload
    then fails within a known ceiling instead of silently hanging. The three
    values are threaded from :class:`StorageObjectSettings`; ``retry_max_attempts``
    is the total attempt count under the ``standard`` retry mode. An upload whose
    body stops moving is bounded too (:class:`_UploadDeadlineSession`).
    """

    config = AioConfig(
        http_session_cls=_UploadDeadlineSession,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        # ``total_max_attempts`` (not ``max_attempts``) so the value is the TOTAL
        # attempt count botocore makes: ``max_attempts`` means retries AFTER the
        # initial request (botocore normalizes it to total + 1), which would make
        # ``retry_max_attempts`` off by one and break the "1 disables retries"
        # contract. ``total_max_attempts=N`` yields exactly N attempts.
        retries={"mode": "standard", "total_max_attempts": retry_max_attempts},
    )
    session = aioboto3.Session(
        aws_access_key_id=access_key, aws_secret_access_key=secret_key
    )

    @asynccontextmanager
    async def _factory() -> AsyncIterator[S3Client]:
        async with session.client("s3", endpoint_url=endpoint, config=config) as client:
            yield _Aioboto3S3Client(client, bucket)

    return _factory
