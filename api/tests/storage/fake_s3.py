"""A minimal in-memory S3 stub for the object-adapter tests (STORAGE.md Section 7.3).

Implements exactly the :class:`~...adapters.object_store.S3Client` surface the
adapter uses, backed by a shared ``dict`` of key -> bytes. A single store is
shared across every client the factory hands out (one bucket), so reads see
prior writes (read-after-write) and the pointer-flip / staged-upload / sweep
behaviour can be proven without any real cloud.

moto was rejected in favour of this stub: moto pulls in the full boto3/botocore
+ werkzeug/responses dependency tree and a heavier startup, for behaviour this
test suite only needs a handful of object ops to exercise. A dict-backed
stub is simpler, has no extra dependency to pin under the 7-day cooldown, and
makes the failure-injection seams (used by the crash-safety tests) trivial.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager

from mc_server_dashboard_api.storage.adapters.object_store import (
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
)

# Store time for a directly seeded object with no stamp. The far-future value
# makes GC tests fail loudly if they forget to give an old object a store time.
# The plugin-cache and JAR-pool fakes use the same sentinel convention.
_UNSTAMPED_STORE_TIME = dt.datetime(9999, 1, 1, tzinfo=dt.UTC)

# Writes stamp the current clock value. The shared S3Client contract controls
# that clock for each write path; ordinary adapter tests default to UTC now.
# The sentinel above is reserved for direct, unstamped test seeding.


class FakeS3Store:
    """The shared bucket contents: an ordered key -> bytes map.

    ``multipart_parts`` records, per key, how many parts the last multipart upload
    consumed. A client-side regression that buffers a stream whole before uploading
    would record a single part, so the per-part streaming contract (Section 7.3) is
    observable in tests.
    """

    def __init__(self, *, clock: Callable[[], dt.datetime] | None = None) -> None:
        self.objects: dict[str, bytes] = {}
        self._clock = clock or (lambda: dt.datetime.now(dt.UTC))
        self.multipart_parts: dict[str, int] = {}
        # Per-key count of completed multipart uploads. Unlike ``multipart_parts``
        # (which records only the last upload's part count, so re-uploading
        # identical content leaves it unchanged), this tally rises on every
        # upload — letting a dedup-skip test prove no second upload occurred.
        self.upload_calls: dict[str, int] = {}
        # Per-key store time, mirroring S3 ``LastModified`` for the JAR-pool GC
        # safety window. Set on every write, as the real backend stamps an
        # object it stores. A key a test seeded directly into ``objects`` has
        # none — see :data:`_UNSTAMPED_STORE_TIME`.
        self.mtimes: dict[str, dt.datetime] = {}
        # In-progress multipart uploads keyed by upload id, each a
        # (key, initiated) pair — the orphan-part sweep input. Tests
        # seed leftovers here; ``abort_multipart_upload`` removes them. When
        # ``list_multipart_uploads_unsupported`` is set the stub raises
        # MultipartUploadsUnsupportedError to model a backend without the operation.
        self.multipart_uploads: dict[str, tuple[str, dt.datetime]] = {}
        self.list_multipart_uploads_unsupported = False
        # Read-path damage injection for the archive readability probe.
        # ``declared_sizes`` overrides what ``head_object`` reports for a key, so a
        # body can be delivered short of the length the store declares.
        # ``read_aborts`` queues, per key, one entry per ``get_object`` attempt: a
        # byte offset at which the body stream raises ObjectStoreUnavailableError
        # (the mid-stream connection teardown), or ``None`` to deliver in full.
        # An exhausted (or absent) queue delivers in full.
        self.declared_sizes: dict[str, int] = {}
        self.read_aborts: dict[str, list[int | None]] = {}


def _sendable(key: str) -> None:
    """Refuse a key that is not UTF-8, as the real client does.

    botocore cannot encode such a key into a request, and the real client names
    that :class:`ObjectKeyUnencodableError`. A fake that stored it would hide the
    refusal from every test.
    """

    try:
        key.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ObjectKeyUnencodableError(f"object key {key!r} is not UTF-8") from exc


class FakeS3Client:
    """An :class:`S3Client` over a shared :class:`FakeS3Store`."""

    def __init__(self, store: FakeS3Store) -> None:
        self._store = store

    async def get_object(
        self, key: str, byte_range: tuple[int, int] | None = None
    ) -> AsyncGenerator[bytes, None]:
        _sendable(key)
        if key not in self._store.objects:
            raise NotFoundError(f"object not found: {key}")
        data = self._store.objects[key]
        if byte_range is not None:
            # The S3 ``Range`` parameter: an inclusive (first, last) pair, and
            # only those bytes come back.
            first, last = byte_range
            data = data[first : last + 1]
        queued = self._store.read_aborts.get(key)
        abort_at = queued.pop(0) if queued else None

        async def _gen() -> AsyncGenerator[bytes, None]:
            if abort_at is not None:
                # Deliver up to the injected offset, then tear the body down the way
                # the real client does on a mid-stream connection abort.
                if abort_at:
                    yield data[:abort_at]
                raise ObjectStoreUnavailableError(f"object store read failed: {key}")
            # Yield in two chunks when large enough so streaming consumers see
            # more than one yield (the bounded-memory contract).
            half = len(data) // 2
            if half:
                yield data[:half]
                yield data[half:]
            else:
                yield data

        return _gen()

    async def put_object(self, key: str, body: bytes) -> None:
        _sendable(key)
        self._store.objects[key] = bytes(body)
        self._store.mtimes[key] = self._store._clock()

    async def put_object_if_absent(self, key: str, body: bytes) -> bool:
        # Check and write with no await between them, so the check-then-write is
        # atomic on the event loop, as the store's If-None-Match is.
        _sendable(key)
        if key in self._store.objects:
            return False
        await self.put_object(key, body)
        return True

    async def upload_multipart(self, key: str, parts: AsyncIterator[bytes]) -> None:
        # Consume part-by-part (never a single whole-body read) and tally the parts,
        # so a client that buffers the stream whole — collapsing to one part — is
        # caught by the bounded-memory assertion in the tests (Section 7.3).
        _sendable(key)
        buf = bytearray()
        count = 0
        async for chunk in parts:
            buf.extend(chunk)
            count += 1
        self._store.objects[key] = bytes(buf)
        self._store.multipart_parts[key] = count
        self._store.upload_calls[key] = self._store.upload_calls.get(key, 0) + 1
        self._store.mtimes[key] = self._store._clock()

    async def head_object(self, key: str) -> int | None:
        _sendable(key)
        obj = self._store.objects.get(key)
        if obj is None:
            return None
        return self._store.declared_sizes.get(key, len(obj))

    async def copy_object(self, src_key: str, dst_key: str) -> None:
        _sendable(src_key)
        _sendable(dst_key)
        if src_key not in self._store.objects:
            raise NotFoundError(f"object not found: {src_key}")
        self._store.objects[dst_key] = self._store.objects[src_key]
        self._store.mtimes[dst_key] = self._store._clock()

    async def delete_object(self, key: str) -> None:
        _sendable(key)
        self._store.objects.pop(key, None)
        self._store.mtimes.pop(key, None)

    async def list_objects(self, prefix: str) -> list[S3Object]:
        _sendable(prefix)
        return [
            S3Object(
                key=key,
                size=len(data),
                last_modified=self._store.mtimes.get(key, _UNSTAMPED_STORE_TIME),
            )
            for key, data in sorted(self._store.objects.items())
            if key.startswith(prefix)
        ]

    async def list_level(self, prefix: str) -> list[S3Object]:
        level: dict[str, S3Object] = {}
        for obj in await FakeS3Client.list_objects(self, prefix):
            if obj.key.endswith("/"):
                continue
            level.setdefault(obj.key[len(prefix) :].partition("/")[0], obj)
        return list(level.values())

    async def first_key(
        self, prefix: str, *, start_after: str | None = None
    ) -> str | None:
        return min(
            (
                key
                for key in self._store.objects
                if key.startswith(prefix) and (start_after is None or key > start_after)
            ),
            default=None,
        )

    async def ping(self) -> None:
        return None

    async def list_multipart_uploads(self, prefix: str) -> list[S3MultipartUpload]:
        if self._store.list_multipart_uploads_unsupported:
            raise MultipartUploadsUnsupportedError("stub: operation unsupported")
        return [
            S3MultipartUpload(key=key, upload_id=upload_id, initiated=initiated)
            for upload_id, (key, initiated) in sorted(
                self._store.multipart_uploads.items()
            )
            if key.startswith(prefix)
        ]

    async def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        # Honour ``key`` like real S3: a key/upload_id mismatch leaves the
        # upload in place — the real backend would return NoSuchUpload there, which the
        # adapter's idempotent translation turns into a no-op. Stays idempotent on a
        # matching pair (pop a present id; absent id is a no-op).
        if self._store.multipart_uploads.get(upload_id, (None, None))[0] == key:
            self._store.multipart_uploads.pop(upload_id, None)


def fake_s3_factory(store: FakeS3Store) -> S3ClientFactory:
    """A client factory yielding fresh :class:`FakeS3Client`s over one store."""

    @asynccontextmanager
    async def _factory() -> AsyncIterator[S3Client]:
        yield FakeS3Client(store)

    return _factory


class _AfterCloseUseError(AssertionError):
    """Raised when the adapter calls a client after its context manager exited."""


class _CloseTrackingClient:
    """Wrap an :class:`S3Client`, refusing every call made after close.

    A factory hands one of these out per ``async with``; once the context exits,
    any further method call on the (now dead) client raises — exactly the
    use-after-close that, with the real aioboto3 client, leaks an aiohttp
    ClientSession/connector.
    """

    def __init__(self, inner: S3Client) -> None:
        self._inner = inner
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        async def _guarded(*args: object, **kwargs: object) -> object:
            if self._closed:
                raise _AfterCloseUseError(
                    f"client.{name} called after the client context closed"
                )
            return await attr(*args, **kwargs)

        return _guarded


def close_tracking_factory(inner: S3ClientFactory) -> S3ClientFactory:
    """Wrap a client factory so every yielded client raises on use-after-close.

    Used by the shared test harness to guard ALL adapter tests against the
    use-after-close class.
    """

    @asynccontextmanager
    async def _factory() -> AsyncIterator[S3Client]:
        async with inner() as real:
            tracker = _CloseTrackingClient(real)
            try:
                yield tracker
            finally:
                tracker.close()

    return _factory
