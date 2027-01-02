"""The object-storage ``Storage`` adapter (``ObjectStorage``), STORAGE.md Section 7.3.

Realizes the full :class:`~...domain.port.Storage` Port over an S3-compatible
object store. The Section 2 tree is a **key-prefix scheme**, not directories
(Section 7.3): the same logical layout — ``communities/<cid>/servers/<sid>/...``,
``jars/<sha>.jar`` — maps to key prefixes, and listings are prefix scans.

Atomic publish is a **pointer-object flip** (Section 4.2): a snapshot is staged
under ``incoming/<transfer>/`` (mirroring the fs layout), then on commit its
objects are server-side copied under a fresh ``snapshots/<id>/`` prefix and the
single ``current.json`` pointer object is atomically overwritten to reference it.
The pointer PUT is the one atomic step — object stores serve a single-object PUT
last-writer-wins with read-after-write, so ``current.json`` references either the
old or the new snapshot prefix at every instant, never a partial. The superseded
prefix and the staging prefix are garbage-collected after the flip; a crash before
the flip leaves an orphan prefix the sweep reclaims (Section 4.3 object column).

Single-file writes (Section 4.4) mutate the live snapshot prefix: the prior
content is copied into ``versions/`` first (Section 5), then the new object is PUT
under the live snapshot prefix and a fresh pointer is written so the published
state stays named explicitly. There are no symlinks, so the traversal defence
(Section 6) only needs the string-level :class:`RelPath` check plus the key being
confined to the server's prefix.

Wire format mirrors the fs adapter: hydrate/snapshot stream a **tar** of the
working set, backups are self-contained ``tar.gz`` objects. Streaming is
bounded-memory: hydrate egress writes a tar one object-chunk at a time (never a
whole object, let alone the whole working set, in RAM); snapshot ingest spools the
incoming tar to local scratch (bounded disk, like the fs adapter) and uploads each
member via multipart so no whole member is held in memory. Backup creation
(:func:`_write_backup_targz`) holds the same per-chunk bound: it writes each
object's body into the gzip stream a chunk at a time.

The S3 calls are confined to the narrow :class:`S3Client` protocol; the concrete
aioboto3 client factory lives in :mod:`.object_client` so the dependency stays at
the very edge and tests run against an in-memory stub.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
import json
import logging
import re
import tarfile
import threading
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, aclosing, asynccontextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import TYPE_CHECKING, Any, BinaryIO, NoReturn, Protocol

from mc_server_dashboard_api import upstream_json
from mc_server_dashboard_api.archive_member import (
    STORAGE_HEADER_LIMITS,
    CappedReader,
    EndCheckedReader,
    GzipReader,
    HeaderCheckedTarInfo,
    HeaderLimits,
    MemberPaths,
    is_canonical_name,
    traversal_reason,
    without_tar_root_prefix,
)
from mc_server_dashboard_api.member_name import key_bytes
from mc_server_dashboard_api.shielded_cleanup import shielded_cleanup
from mc_server_dashboard_api.storage.adapters.failure_seam import (
    FailureSeam,
    PublishPhase,
)
from mc_server_dashboard_api.storage.adapters.fs import (
    KEPT_BACKUP_RECORD,
    _acquire_off_loop,
    _CappedTarGz,
    _close_abandoned,
    _close_off_loop,
    _create_spool,
    _discard_spool,
    _format_generation_marker,
    _format_kept_backup,
    _parse_generation_marker,
    _parse_kept_backup,
    _run_spool_writer,
    _stored_server_scope,
    _translating_io_faults,
    _writing_off_loop,
    reclaim_temp_dir_spools,
)
from mc_server_dashboard_api.storage.adapters.object_key import (
    escape_key_name,
    unescape_key_name,
)
from mc_server_dashboard_api.storage.domain.errors import (
    ArchiveTooLargeError,
    ArchiveUnreadableError,
    FileTooLargeToReadError,
    IncompleteTransferError,
    IntegrityCheckError,
    MissingRegionsError,
    NotFoundError,
    ObjectStoreUnavailableError,
    ObjectStoreUnreachableError,
    PathIsADirectoryError,
    PathOccupiedError,
    PathTraversalError,
    PrunedStoreError,
    PublisherFencedError,
    RestorePartiallyPublishedError,
    RestorePublicationUnknownError,
    SnapshotHandleError,
    StaleGenerationError,
)
from mc_server_dashboard_api.storage.domain.port import (
    API_EDIT_PUBLISHER,
    RESTORE_PUBLISHER,
    BackupEntry,
    ByteStream,
    DirEntry,
    ExclusionFence,
    HydrateSource,
    JarPoolEntry,
    JarPoolStats,
    PropertiesCheck,
    PublisherFence,
    SearchView,
    SnapshotHandle,
    Storage,
    StoredServer,
    SubtreeExtent,
    WorkingSetView,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    VERSION_ORIGIN_SUFFIX,
    BackupKey,
    CommunityId,
    FileVersion,
    GenerationStamp,
    JarKey,
    RelPath,
    ServerId,
    SnapshotId,
    VersionId,
    VersionOrigin,
    decode_version_origin,
    encode_version_origin,
    is_reserved_root_member,
    is_version_ring_member,
)
from mc_server_dashboard_api.storage.integrity.archive import (
    GzipReadProbe,
    archive_read_errors_as_verdicts,
    member_name_reason,
    refuse_unrestorable_member,
)
from mc_server_dashboard_api.storage.integrity.region import (
    RegionFinding,
    WorkingSetReport,
    check_region_bytes,
    compare_region_name_sets,
)

# Egress chunk size for hydrate / JAR streaming (one tar member-chunk at a time).
_CHUNK = 1024 * 1024
# Multipart part size for member upload (the S3 minimum is 5 MiB for non-final
# parts; the stub does not care, but production must respect it).
_PART = 8 * 1024 * 1024
_DEFAULT_VERSION_RETENTION = 10
# Decompressed-size cap for restore extraction. The compressed archive object is
# bounded on the way in, but a gzip member can expand ~1000x; the cumulative
# DECOMPRESSED bytes are counted as members are streamed to staging so a bomb
# cannot fill the store. 8 GiB bounds the amplification while covering a real
# Minecraft world. Every byte of the decompressed stream counts, as at the upload
# gate, whose cap is the same 8 GiB, and the backup writer stays under it.
_DEFAULT_MAX_RESTORE_BYTES = 8 * 1024 * 1024 * 1024
# The most members a backup the writer writes may hold, one a snapshot object:
# the backup upload gate's entry cap, so a backup the platform writes uploads
# again. Restore has no entry cap.
_DEFAULT_MAX_BACKUP_ENTRIES = 1_000_000
# The single pointer object naming the live snapshot prefix (Section 4.2).
_POINTER = "current.json"
# The single marker object holding the working-set generation AND the publishing
# Worker id: line 1 is the generation ``commit_snapshot`` bumps
# (and the hydrate data plane stamps onto a transfer), line 2 (optional) is the
# Worker id that published ``current``. The publish-time generation guard reads the
# publisher to allow a same-Worker re-publish (lost-response self-heal) while
# refusing a different-Worker stale publish (A->B->A). Both live in ONE object so a
# single atomic PUT keeps the (generation, publisher) pair consistent — a crash
# between two separate writes could attribute the previous publisher to the new
# generation and invert the guard. Line 3 (optional) is the base that publisher
# declared, in the same object for the same reason.
_GENERATION = "generation"
# Zero-byte marker object placed inside a directory prefix by ``make_dir`` so the
# otherwise-empty prefix is visible in listings.
_DIR_MARKER = ".dir"
# Age threshold below which an in-progress multipart upload is left alone by the
# sweep: only uploads initiated more than this long ago are aborted,
# so a live ``put_backup``/``upload_multipart`` is never aborted out from under
# itself. Mirrors the fs adapter's spool-sweep age guard.
_MULTIPART_SWEEP_MIN_AGE_S = 3600
# Pause before the backup readability probe re-reads a body that ended early, so
# a momentary fault has a chance to clear: a blip then reads back complete, and
# only genuinely persistent damage stops short again. Short enough to be
# irrelevant next to the full read it precedes, and only ever paid on the failure
# path.
_REPROBE_BACKOFF_S = 1.0
# The reads that confirm which snapshot the pointer names after a restore's
# pointer write failed, and the first pause between them (doubled).
_FLIP_CONFIRM_ATTEMPTS = 3
_FLIP_CONFIRM_BACKOFF_S = 0.05
# The tag of a snapshot prefix whose names are escaped (:mod:`.object_key`), as
# the names below every staging prefix are. A snapshot prefix without it holds
# its names as they are.
_ESCAPED_SNAPSHOT_TAG = "e1-"

if TYPE_CHECKING:
    from mc_server_dashboard_api.storage.adapters.ownership import (
        ObjectStoreOwnership,
    )

_LOG = logging.getLogger(__name__)


class KeyNamespace(StrEnum):
    """The top-level key prefixes the API writes objects under.

    The one place a namespace is named: every key builder -- this adapter's, the
    resource-pack store's, the plugin-cache store's -- takes its prefix from here,
    and the multipart sweep walks every member. A namespace added here is swept with
    no further change, so an upload cannot land where the sweep does not look.
    """

    COMMUNITIES = "communities/"
    JARS = "jars/"
    PLUGIN_CACHE = "plugin-cache/"
    RESOURCE_PACKS = "resource-packs/"


@dataclass(frozen=True)
class S3Object:
    """One object from a prefix listing: its full key, byte size, and mtime.

    ``last_modified`` is the object's store time (S3 ``LastModified``), the input
    the JAR-pool GC safety window reads; it is timezone-aware UTC.
    """

    key: str
    size: int
    last_modified: dt.datetime


@dataclass(frozen=True)
class S3MultipartUpload:
    """One in-progress multipart upload from a ListMultipartUploads scan.

    ``initiated`` is the S3 ``Initiated`` timestamp (timezone-aware UTC); the sweep
    reads it to abort only uploads older than its age threshold, so a live upload is
    never aborted out from under ``put_backup``/``upload_multipart``.
    """

    key: str
    upload_id: str
    initiated: dt.datetime


class MultipartUploadsUnsupportedError(Exception):
    """The store does not support ListMultipartUploads.

    Raised by :meth:`S3Client.list_multipart_uploads` when the backend rejects the
    operation (e.g. a SeaweedFS build without it). The sweep catches this, logs a
    WARN advising the ``AbortIncompleteMultipartUpload`` bucket lifecycle rule, and
    continues — orphan-part hygiene degrades to the lifecycle rule rather than
    failing the whole sweep.
    """


class ConditionalPutUnsupportedError(Exception):
    """The store rejects a conditional (If-None-Match) PutObject.

    Raised by :meth:`S3Client.put_object_if_absent` when the backend refuses the
    condition as unsupported. The owner-marker claim falls back to a plain put and
    reads the marker back.
    """


class S3Client(Protocol):
    """The handful of S3 operations the object adapter uses (Section 7.3).

    An async client scoped to one bucket. The concrete aioboto3 implementation
    lives in :mod:`.object_client`; tests provide an in-memory stub. Keeping the
    surface this narrow is what lets the pointer-flip / staged-upload / sweep
    behaviour be proven against a fake without any real cloud.
    """

    async def get_object(
        self, key: str, byte_range: tuple[int, int] | None = None
    ) -> AsyncGenerator[bytes, None]:
        """Stream an object's body in chunks. Raises :class:`NotFoundError`.

        Closing the generator closes the response body.

        ``byte_range`` is an inclusive ``(first, last)`` pair sent as the S3
        ``Range`` parameter, so only those bytes cross the network.
        """
        ...

    async def put_object(self, key: str, body: bytes) -> None:
        """Write a whole object atomically (single PUT, last-writer-wins)."""
        ...

    async def put_object_if_absent(self, key: str, body: bytes) -> bool:
        """Write a whole object only if none exists at ``key`` (If-None-Match: *).

        Returns ``False``, writing nothing, when an object is already there. Raises
        :class:`ConditionalPutUnsupportedError` if the backend rejects the
        condition.
        """
        ...

    async def upload_multipart(self, key: str, parts: AsyncIterator[bytes]) -> None:
        """Write an object from a stream of parts without buffering it whole."""
        ...

    async def head_object(self, key: str) -> int | None:
        """Return the object's size, or ``None`` if it does not exist."""
        ...

    async def copy_object(self, src_key: str, dst_key: str) -> None:
        """Server-side copy one object (no bytes through the API)."""
        ...

    async def delete_object(self, key: str) -> None:
        """Delete one object. Idempotent (no error if absent)."""
        ...

    async def list_objects(self, prefix: str) -> list[S3Object]:
        """List every object whose key starts with ``prefix`` (a prefix scan)."""
        ...

    async def list_level(self, prefix: str) -> list[S3Object]:
        """List the objects directly below ``prefix``, which ends in ``/``, and one
        object from each folder there.

        It costs what the level holds, not what is below it. A folder without a key is
        left out, as a prefix scan has nothing of it. A folder's own key, which ends in
        ``/``, counts as none, so one never stands for a folder in place of a file.
        """
        ...

    async def first_key(
        self, prefix: str, *, start_after: str | None = None
    ) -> str | None:
        """The lowest key that starts with ``prefix`` (and sorts after
        ``start_after``), or ``None`` if there is none.

        It reads listing pages of the store's default size and stops at the first
        key, following a truncated page that holds none. A bucket that does not
        exist yet holds none.
        """
        ...

    async def ping(self) -> None:
        """Make one bounded request to the bucket, raising if the store cannot
        answer it.

        A bucket that does not exist yet answers; an outage is typed, as for
        ``list_objects``.
        """
        ...

    async def list_multipart_uploads(self, prefix: str) -> list[S3MultipartUpload]:
        """List in-progress multipart uploads whose key starts with ``prefix``.

        Raises :class:`MultipartUploadsUnsupportedError` if the backend rejects the
        operation.
        """
        ...

    async def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        """Abort one in-progress multipart upload, discarding its parts. Idempotent."""
        ...


# A factory yielding a per-operation client context manager, so the aioboto3
# session/client lifecycle stays inside the adapter's own calls. An
# ``asynccontextmanager``-decorated async generator satisfies this shape.
S3ClientFactory = Callable[[], AbstractAsyncContextManager[S3Client]]


class shielded_exit(AbstractAsyncContextManager[S3Client]):  # noqa: N801
    """Enter ``client`` as usual; run its exit shielded from cancellation.

    For the read streams a download holds open. When the client disconnects while
    a read is pending, the response's cancel scope throws the cancellation into
    that read and the stream unwinds through this exit — still inside the
    cancelled scope, where every further ``await`` is cancelled again. Releasing
    an S3 client awaits, so unshielded it would be abandoned halfway: the
    connection is never returned. Shielding only the exit keeps the read itself
    cancellable. The shield has a budget: an exit that never completes is
    abandoned, with a warning, rather than holding the response task for good.
    """

    def __init__(self, client: AbstractAsyncContextManager[S3Client]) -> None:
        self._client = client

    async def __aenter__(self) -> S3Client:
        return await self._client.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        suppress: bool | None = None
        with shielded_cleanup("S3 client exit"):
            suppress = await self._client.__aexit__(exc_type, exc_val, exc_tb)
        return suppress


class _ObjectSnapshotHandle(SnapshotHandle):
    """Names one ``incoming/<transfer>/`` staging prefix for an in-flight snapshot."""

    def __init__(
        self, community_id: CommunityId, server_id: ServerId, transfer_id: str
    ) -> None:
        self.community_id = community_id
        self.server_id = server_id
        self.transfer_id = transfer_id
        # Set true on commit/abort so a reused handle is rejected (protocol safety).
        self.consumed = False


@dataclass(frozen=True)
class _ArchiveProbe:
    """The outcome of one end-to-end read of a stored backup archive.

    Three outcomes, kept apart because they mean different things: both fields
    ``None`` is a sound archive; ``defect`` is a content verdict that no second
    opinion can change (a gzip stream that does not decompress, a body longer than
    declared); ``ended_at`` is the byte count the body stopped at — whether by a
    transport teardown or a clean early EOF — which on its own says nothing,
    because only whether a re-read also ends short distinguishes damage from an
    outage.

    ``cause`` carries the transport error the read failed with, so the eventual
    ``ObjectStoreUnavailableError`` can chain to it: without it the operator sees
    "the store could not serve the body" and never the aiohttp/botocore error that
    says *why*, which is what makes the broad ``except`` in ``_iter_body``
    diagnosable rather than a black hole.
    """

    defect: str | None = None
    ended_at: int | None = None
    cause: BaseException | None = None


class ObjectStorage(Storage):
    """S3-compatible object-store-backed :class:`Storage` (STORAGE.md Section 7.3).

    ``client_factory`` yields a bucket-scoped :class:`S3Client` per operation.
    ``version_retention`` bounds per-file retained versions (Section 5).
    ``failure_seam`` is the crash-injection hook for the publish-phase tests
    (Section 4.3); production uses the no-op default. ``ownership`` is the
    bucket's owner marker: with one, the sweep runs only while the marker names
    this installation (Section 4.3). The app always passes it.

    Active-reader leases (Section 4.3) are adapter-local, like the fs adapter: an
    open hydrate stream pins the snapshot prefix it is reading so a concurrent
    publish/sweep does not GC it out from under the reader.
    """

    def __init__(
        self,
        client_factory: S3ClientFactory,
        *,
        version_retention: int = _DEFAULT_VERSION_RETENTION,
        max_restore_bytes: int = _DEFAULT_MAX_RESTORE_BYTES,
        max_backup_entries: int = _DEFAULT_MAX_BACKUP_ENTRIES,
        failure_seam: FailureSeam | None = None,
        ownership: ObjectStoreOwnership | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._ownership = ownership
        self._version_retention = version_retention
        self._max_restore_bytes = max_restore_bytes
        self._max_backup_entries = max_backup_entries
        self._seam = failure_seam or FailureSeam()
        self._temp_dir_reclaimed = False
        # The version each file's last edit kept, until that edit succeeds
        # (Section 5), keyed by the file's ring. Read and written under the
        # server lock. In memory, like that lock: a restart forgets every entry.
        self._pending_versions: dict[str, str] = {}
        self._leases: dict[str, int] = {}
        # Active-staging handles: the ``incoming/<transfer>/`` prefix of each
        # in-flight transfer is held here for the life of its handle (begin ->
        # commit/abort) so a concurrently scheduled sweep does not GC its staging
        # objects out from under the active stream. Unlike the fs
        # adapter, object staging has no on-store marker, so this in-process set is
        # the pin; a crash leftover has no in-process handle by definition, so a
        # fresh process's sweep still reclaims it. Guarded by ``_lease_lock``
        # alongside the reader leases.
        self._active_staging: set[str] = set()
        # In-flight publishes: the ``snapshots/<id>/`` prefix a
        # publish copies into is held here from before its first write until its
        # pointer flip, so the sweep keeps it however long the copy runs. In
        # process only, like the staging pins: the API is one process per store
        # (STORAGE.md Section 4.3). Guarded by ``_lease_lock``.
        self._publishing: set[str] = set()
        self._lease_lock = threading.Lock()
        # Per-server publish/edit serialization. Every authoritative
        # mutation of ``current/`` and its generation marker — a snapshot commit, a
        # backup restore, and each in-place file edit — takes the server's lock for
        # the mutate+bump critical section, closing the upload-window clobber the
        # pre-stream data-plane guard cannot: ``commit_snapshot`` re-reads the
        # generation and bumps under the same lock an edit takes, so an edit cannot
        # land between the commit's stale re-check and its pointer flip. The adapter
        # is async on one event loop, so an ``asyncio.Lock`` (not a thread lock) is
        # the right primitive. Locks are created lazily and never reclaimed (one per
        # server is negligible; reclaim would re-introduce the race the lock closes).
        # IN-PROCESS ONLY: this serializes within ONE API process, as the
        # in-process staging leases do. A multi-process deployment would need a
        # shared lock (e.g. a conditional-write/compare-and-set on the pointer) or
        # it silently reopens this race.
        self._server_locks: dict[str, asyncio.Lock] = {}

    async def check_reachable(self, *, endpoint: str, bucket: str) -> None:
        """Probe the object store with one bounded request, failing fast.

        Called at API boot before the crash-recovery sweep so a misconfigured or
        unreachable backend surfaces immediately with a clear diagnostic naming
        the endpoint and bucket, instead of degrading silently and failing only at
        the first runtime storage operation. One request, however large the
        bucket.
        """

        try:
            async with self._client_factory() as client:
                await client.ping()
        except Exception as exc:
            raise RuntimeError(
                f"Object storage unreachable at endpoint {endpoint!r}, "
                f"bucket {bucket!r}: {exc}"
            ) from exc

    def _server_lock(
        self, community_id: CommunityId, server_id: ServerId
    ) -> asyncio.Lock:
        prefix = self._server_prefix(community_id, server_id)
        lock = self._server_locks.get(prefix)
        if lock is None:
            lock = asyncio.Lock()
            self._server_locks[prefix] = lock
        return lock

    def _server_prefix(self, community_id: CommunityId, server_id: ServerId) -> str:
        namespace = KeyNamespace.COMMUNITIES
        return f"{namespace}{community_id.value}/servers/{server_id.value}/"

    def _pointer_key(self, community_id: CommunityId, server_id: ServerId) -> str:
        return self._server_prefix(community_id, server_id) + _POINTER

    def _snapshot_prefix(
        self, community_id: CommunityId, server_id: ServerId, snapshot_id: str
    ) -> str:
        return (
            self._server_prefix(community_id, server_id) + f"snapshots/{snapshot_id}/"
        )

    def _incoming_prefix(
        self, community_id: CommunityId, server_id: ServerId, transfer_id: str
    ) -> str:
        return self._server_prefix(community_id, server_id) + f"incoming/{transfer_id}/"

    def _versions_prefix(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> str:
        # Escaped always: a ``RelPath`` holds no DEL, so a key written before the
        # escaping reads the same either way.
        sub = escape_key_name("/".join(rel_path.parts))
        return self._server_prefix(community_id, server_id) + f"versions/{sub}/"

    def _backup_key(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> str:
        return (
            self._server_prefix(community_id, server_id) + f"backups/{key.value}.tar.gz"
        )

    def _jar_key(self, key: JarKey) -> str:
        return f"{KeyNamespace.JARS}{key.sha256}.jar"

    def _acquire_lease(self, prefix: str) -> None:
        with self._lease_lock:
            self._leases[prefix] = self._leases.get(prefix, 0) + 1

    def _release_lease(self, prefix: str) -> None:
        with self._lease_lock:
            remaining = self._leases.get(prefix, 0) - 1
            if remaining > 0:
                self._leases[prefix] = remaining
            else:
                self._leases.pop(prefix, None)

    def _is_leased(self, prefix: str) -> bool:
        with self._lease_lock:
            return self._leases.get(prefix, 0) > 0

    def _register_staging(self, incoming_prefix: str) -> None:
        with self._lease_lock:
            self._active_staging.add(incoming_prefix)

    def _release_staging(self, incoming_prefix: str) -> None:
        with self._lease_lock:
            self._active_staging.discard(incoming_prefix)

    def _is_staging_active(self, incoming_prefix: str) -> bool:
        with self._lease_lock:
            return incoming_prefix in self._active_staging

    def _register_publish(self, snapshot_prefix: str) -> None:
        with self._lease_lock:
            self._publishing.add(snapshot_prefix)

    def _release_publish(self, snapshot_prefix: str) -> None:
        with self._lease_lock:
            self._publishing.discard(snapshot_prefix)

    def _is_publishing(self, snapshot_prefix: str) -> bool:
        with self._lease_lock:
            return snapshot_prefix in self._publishing

    async def _read_pointer(self, client: S3Client, server_prefix: str) -> str | None:
        """Return the live snapshot prefix named by ``current.json``, or ``None``.

        A body that is not a pointer -- not JSON, not a JSON object, or one whose
        ``snapshot`` is missing or not a string -- raises ``ValueError``.
        """

        key = server_prefix + _POINTER
        if await client.head_object(key) is None:
            return None
        body = upstream_json.loads(await _read_all(client, key))
        value = body.get("snapshot") if isinstance(body, dict) else None
        if not isinstance(value, str):
            raise ValueError(f"pointer {key!r} names no snapshot")
        return value

    async def _read_marker(
        self, client: S3Client, server_prefix: str
    ) -> GenerationStamp:
        """Return the marker, or generation 0 with no publisher when absent.

        Line 1 is the generation; line 2 (optional) is the publishing Worker id;
        line 3 (optional) the base it declared. An unreadable generation (never
        published, or a corrupt value) falls back to a generation of 0 / no
        publisher.
        """

        key = server_prefix + _GENERATION
        if await client.head_object(key) is None:
            return GenerationStamp(0)
        return _parse_generation_marker((await _read_all(client, key)).decode())

    async def _read_generation(self, client: S3Client, server_prefix: str) -> int:
        """Return the working-set generation marker, or 0 when absent/unreadable."""

        return (await self._read_marker(client, server_prefix)).generation

    async def _read_publisher(self, client: S3Client, server_prefix: str) -> str | None:
        """Return the publisher the marker records for the latest write: a Worker
        id or an API sentinel, or ``None``."""

        return (await self._read_marker(client, server_prefix)).publisher

    async def _bump_generation(
        self,
        client: S3Client,
        server_prefix: str,
        publisher: str | None,
        base: int | None = None,
        snapshot: str | None = None,
    ) -> int:
        """Bump the generation and record the publisher in ONE marker object.

        A read-modify-write of the single combined marker: line 1 the bumped
        generation, line 2 the publishing Worker id (omitted when None), line 3 the
        base it declared and line 4 the snapshot prefix it is about to flip the
        pointer to (only a snapshot commit passes them). Writing them as one
        atomic PUT keeps the three consistent — a crash between two separate writes
        could attribute the previous publisher to the new generation and invert the
        publish-time guard. Every caller holds the per-server lock, so the
        read-modify-write is not contended.
        """

        new_generation = await self._read_generation(client, server_prefix) + 1
        body = _format_generation_marker(new_generation, publisher, base, snapshot)
        await client.put_object(server_prefix + _GENERATION, body.encode())
        return new_generation

    async def _live_snapshot_prefix(
        self, client: S3Client, community_id: CommunityId, server_id: ServerId
    ) -> str:
        prefix = await self._read_pointer(
            client, self._server_prefix(community_id, server_id)
        )
        if prefix is None:
            raise NotFoundError(f"no published snapshot for server {server_id.value}")
        return prefix

    async def _lease_live_snapshot(
        self, client: S3Client, community_id: CommunityId, server_id: ServerId
    ) -> str:
        """Resolve live snapshot prefix and lease it, verified.

        After leasing, re-read the pointer. If it still matches, the lease was
        acquired before any GC decision. If it changed (concurrent flip),
        release and retry.
        """

        server_prefix = self._server_prefix(community_id, server_id)
        while True:
            prefix = await self._live_snapshot_prefix(client, community_id, server_id)
            self._acquire_lease(prefix)
            try:
                recheck = await self._read_pointer(client, server_prefix)
            except BaseException:
                self._release_lease(prefix)
                raise
            if recheck == prefix:
                return prefix
            self._release_lease(prefix)

    def _safe_subkey(self, rel_path: RelPath) -> str:
        """Derive the name below a snapshot prefix from ``rel_path``, confined to it.

        ``RelPath`` already rejected absolute paths and ``..`` at the string level
        (the only vector on object storage — there are no symlinks). Re-checking the
        normalised result keeps the containment guarantee explicit (Section 6): a
        suffix that would escape its prefix is refused, never silently clamped.
        """

        sub = "/".join(rel_path.parts)
        if sub.startswith("/") or ".." in PurePosixPath(sub or ".").parts:
            raise PathTraversalError(
                f"rel_path {rel_path.value!r} escapes the server prefix"
            )
        return sub

    async def sweep(self) -> None:
        """GC orphaned staging + superseded snapshot prefixes, idempotently.

        Keyed off each server's live pointer (Section 4.3): every object under a
        ``snapshots/<id>/`` prefix the pointer does not name is unreferenced and is
        deleted, and every ``incoming/`` object is leftover and is deleted. Safe to
        re-run; never touches the prefix the pointer resolves to. A superseded
        prefix an active hydrate reader still leases is skipped and reclaimed by a
        later sweep once the reader releases (Section 4.3).

        In-flight publish: a snapshot commit, a backup restore
        and a first file write copy into a fresh ``snapshots/<id>/`` prefix before
        they flip the pointer onto it, and the copy can take minutes. Until the
        flip no pointer names that prefix. The publish registers it in memory
        before its first write and releases it only after the flip. The sweep
        decides once per candidate prefix, at that moment rather than from the
        listing. It reads the registration first, then the pointer, so a prefix it
        finds unregistered was either flipped already, which the pointer read then
        shows, or abandoned. A hydrate reader's lease is read last: it is
        taken on a live prefix and outlives the flip. A candidate that is
        registered, live or reader-leased is kept. The registration is in process,
        so this holds for the one API process a store has; a crashed process's
        abandoned prefix is reclaimed by the next startup sweep, before the API
        serves. The sweep runs at API startup and then on a periodic loop
        (``storage_sweep.interval_seconds``, daily by default); a pass that
        overlaps a publish keeps the prefix that publish is filling.

        Unreadable pointer: a server whose pointer the store answers with a
        fault, or whose body is not a pointer, is logged at ERROR and keeps
        every snapshot, and the pass goes on with the next server. Its
        ``incoming/`` objects, which the listing returns before its snapshots,
        are reclaimed as usual. A store that gives no answer at all
        (``ObjectStoreUnreachableError``) ends the pass.

        In-flight staging: a transfer staged but not yet committed has
        no live pointer to re-read against, so it is pinned instead by an in-process
        active-staging lease taken at ``begin_snapshot`` and released at
        commit/abort. The ``incoming/`` branch below skips any prefix whose lease is
        still active, so a sweep scheduled concurrently with an in-flight stage
        leaves its staging objects intact. A crash leftover has no in-process handle
        by definition, so a fresh process's sweep still reclaims it.

        Orphan multipart uploads: a hard crash mid-``put_backup`` (or
        mid-snapshot-member upload) leaves in-progress multipart upload parts that
        never complete and are never listed as objects, so the prefix sweep above
        cannot see them. They are reclaimed separately by ``_sweep_multipart`` via
        ListMultipartUploads + AbortMultipartUpload, with an age threshold so a live
        upload is never aborted. If the backend does not support ListMultipartUploads
        the sweep degrades to a WARN advising the ``AbortIncompleteMultipartUpload``
        bucket lifecycle rule and continues the rest of the sweep.

        Ownership: leases pin only this process's transfers, so in a
        bucket another database's API also uses, the sweep would delete that API's
        staging and abort its uploads. The pass therefore re-reads the owner marker
        first and is refused, with an ERROR, unless the marker names this
        installation.

        Local spools: the first pass, which runs before the API serves, also removes the
        archive spools a killed process left in the system temp dir. Later passes do
        not: a spool of this process may be in use then.
        """

        if not self._temp_dir_reclaimed:
            self._temp_dir_reclaimed = True
            await asyncio.to_thread(reclaim_temp_dir_spools)
        if self._ownership is not None:
            refusal = await self._ownership.refusal()
            if refusal is not None:
                _LOG.error("storage sweep refused: %s", refusal)
                return
        async with self._client_factory() as client:
            objs = await client.list_objects(KeyNamespace.COMMUNITIES)
            for server_prefix, keys in _group_by_server(objs).items():
                await self._sweep_server(client, server_prefix, keys)
            await self._sweep_multipart(client)

    async def _sweep_multipart(self, client: S3Client) -> None:
        """Abort orphan in-progress multipart uploads older than the age threshold.

        A crash mid-``put_backup`` (or mid-snapshot-member upload) leaves multipart
        parts that the object-listing sweep cannot see. List the
        in-progress uploads under every :class:`KeyNamespace` -- ``communities/``
        (snapshot members, backups), ``jars/`` (``put_jar``), and the
        resource-pack and plugin-cache stores' namespaces, which share the bucket
        and upload via multipart too -- and abort only those
        initiated more than ``_MULTIPART_SWEEP_MIN_AGE_S`` ago, so a live upload is
        never aborted. A backend that does not support ListMultipartUploads degrades
        to a WARN advising the ``AbortIncompleteMultipartUpload`` bucket lifecycle
        rule, leaving the rest of the sweep intact.
        """

        try:
            uploads = [
                upload
                for prefix in KeyNamespace
                for upload in await client.list_multipart_uploads(prefix)
            ]
        except MultipartUploadsUnsupportedError:
            _LOG.warning(
                "object store does not support ListMultipartUploads; orphan "
                "multipart upload parts will not be aborted by the sweep — configure "
                "an AbortIncompleteMultipartUpload bucket lifecycle rule instead "
                "(issue #903)"
            )
            return
        now = dt.datetime.now(dt.UTC)
        for upload in uploads:
            age = (now - upload.initiated).total_seconds()
            if age >= _MULTIPART_SWEEP_MIN_AGE_S:
                await client.abort_multipart_upload(upload.key, upload.upload_id)

    async def _sweep_server(
        self, client: S3Client, server_prefix: str, keys: list[str]
    ) -> None:
        # One re-read decision per candidate snapshot prefix (not per key): the
        # first object encountered under a prefix re-reads the pointer and caches
        # whether to delete that whole prefix.
        delete_prefix: dict[str, bool] = {}
        for key in keys:
            rest = key[len(server_prefix) :]
            if rest.startswith("incoming/"):
                # Skip an in-flight transfer's staging objects: the prefix is pinned
                # by an active-staging lease until commit/abort. A crash leftover
                # has no in-process handle, so it is not skipped.
                incoming_prefix = server_prefix + "/".join(rest.split("/")[:2]) + "/"
                if not self._is_staging_active(incoming_prefix):
                    await client.delete_object(key)
            elif rest.startswith("snapshots/"):
                snap_prefix = server_prefix + "/".join(rest.split("/")[:2]) + "/"
                if snap_prefix not in delete_prefix:
                    # Decide immediately before the first delete under this prefix.
                    # A prefix a publish still fills is kept, checked
                    # before the pointer because a publish is released only after
                    # its flip. Then re-read the pointer: a concurrent publish may
                    # have flipped it onto the candidate after the listing was taken.
                    # A superseded prefix a hydrate reader leases is
                    # kept too (Section 4.3), checked after the pointer because the
                    # lease outlives the flip.
                    filling = self._is_publishing(snap_prefix)
                    try:
                        live = await self._read_pointer(client, server_prefix)
                    except ObjectStoreUnreachableError:
                        raise
                    except (ObjectStoreUnavailableError, ValueError):
                        # A pointer the store answers with a fault, or a body that
                        # is not a pointer (``ValueError``), names no live
                        # snapshot, so none of this server's snapshots can be told
                        # an orphan. The pass goes on with the next server.
                        _LOG.exception(
                            "storage sweep skipped %r: its pointer could not be "
                            "read, so none of its snapshots was reclaimed",
                            server_prefix,
                        )
                        return
                    delete_prefix[snap_prefix] = (
                        not filling
                        and snap_prefix != live
                        and not self._is_leased(snap_prefix)
                    )
                if delete_prefix[snap_prefix]:
                    await client.delete_object(key)

    def open_hydrate_source(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        *,
        exclude: frozenset[str] = frozenset(),
    ) -> HydrateSource:
        # The live snapshot is resolved and leased on the FIRST iteration (not at
        # open time), mirroring the fs adapter: a stream opened but never iterated
        # never pins a prefix, and the leased prefix is exactly the one streamed
        # (Section 4.3).
        #
        # The generation is read atomically with the lease under the per-server async
        # lock: a bump between a standalone generation read and the
        # deferred lease would mislabel the served bytes, wedging the session's
        # publishes.
        source = HydrateSource.__new__(HydrateSource)
        source.generation = None
        source._inner = self._hydrate_gen(community_id, server_id, source, exclude)
        return source

    async def _hydrate_gen(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        source: HydrateSource,
        exclude: frozenset[str] = frozenset(),
    ) -> AsyncIterator[bytes]:
        # The lease is released after the tar, its bodies and the client are
        # closed, so nothing this stream opened outlives it.
        snapshot_prefix: str | None = None
        try:
            async with self._client_factory() as client:
                server_prefix = self._server_prefix(community_id, server_id)
                snapshot_prefix = await self._lease_live_snapshot(
                    client, community_id, server_id
                )
                # Read the generation under the server lock: the lease
                # is already verified above (pointer still matches), and the lock
                # prevents a concurrent publish from bumping the marker between
                # verification and read. Re-verify the pointer under the lock: if it
                # changed, the generation we'd read belongs to the NEW snapshot (a
                # publish slipped between the lease verification and here). Release
                # and re-lease in that case.
                while True:
                    async with self._server_lock(community_id, server_id):
                        current_pointer = await self._read_pointer(
                            client, server_prefix
                        )
                        if current_pointer == snapshot_prefix:
                            source.generation = await self._read_generation(
                                client, server_prefix
                            )
                            break
                    # A publish slipped between lease and lock — acquire the new
                    # lease BEFORE releasing the old so a cancellation between
                    # the two cannot leave snapshot_prefix pointing at an
                    # already-released prefix (double-release in the finally).
                    new_prefix = await self._lease_live_snapshot(
                        client, community_id, server_id
                    )
                    self._release_lease(snapshot_prefix)
                    snapshot_prefix = new_prefix
                members = _named(
                    sorted(
                        await client.list_objects(snapshot_prefix), key=lambda o: o.key
                    ),
                    snapshot_prefix,
                    "hydrate",
                )
                # Scrub the legacy poisoned ``<snapshot>//.dir`` keys
                # (:func:`_is_poisoned_key_suffix`): the Worker's hydrate unpack
                # (``safeRel``) rejects their absolute member, which would block
                # hydrate forever.
                members = [
                    (name, m)
                    for name, m in members
                    if not _is_poisoned_key_suffix(name)
                ]
                # Filter out excluded top-level members: the relative name's first
                # path segment is checked against the set.
                if exclude:
                    members = [
                        (name, m)
                        for name, m in members
                        if name.split("/", 1)[0] not in exclude
                    ]
                async with aclosing(_tar_stream_from_objects(client, members)) as tar:
                    async for chunk in tar:
                        yield chunk
        finally:
            if snapshot_prefix is not None:
                self._release_lease(snapshot_prefix)

    async def begin_snapshot(
        self, community_id: CommunityId, server_id: ServerId
    ) -> SnapshotHandle:
        # No prefix to pre-create on object storage; objects appear on first PUT.
        # Register the staging prefix as active so a concurrent sweep skips its
        # incoming/ objects until commit/abort releases it.
        transfer_id = uuid.uuid4().hex
        self._register_staging(
            self._incoming_prefix(community_id, server_id, transfer_id)
        )
        return _ObjectSnapshotHandle(community_id, server_id, transfer_id)

    async def write_snapshot(
        self,
        handle: SnapshotHandle,
        stream: ByteStream,
        *,
        expected_base: int | None = None,
    ) -> None:
        # ``expected_base`` is unused: unlike the fs spool, nothing here reads the
        # staging back, so a prune mid-stream surfaces at commit.
        del expected_base
        h = _as_object_handle(handle)
        if h.consumed:
            raise SnapshotHandleError("snapshot handle already committed or aborted")
        incoming = self._incoming_prefix(h.community_id, h.server_id, h.transfer_id)
        # Spool the incoming tar to local scratch (bounded disk, like the fs
        # adapter), then walk it once, uploading each member as its own object via
        # multipart so no whole member is held in RAM. ``..``/absolute members are
        # refused, the tar-side traversal defence.
        async with self._client_factory() as client:
            spool = await _spool_stream(stream, ".snapshot.", ".tar")
            try:
                async with aclosing(_snapshot_file_members(spool)) as members:
                    async for name, parts in members:
                        await client.upload_multipart(_key(incoming, name), parts)
            finally:
                await _discard_spool(spool, raise_fault=False)

    async def commit_snapshot(
        self,
        handle: SnapshotHandle,
        *,
        publisher: str | None = None,
        expected_base: int | None = None,
        publisher_fence: PublisherFence | None = None,
        declared_base: int | None = None,
    ) -> int:
        h = _as_object_handle(handle)
        if h.consumed:
            raise SnapshotHandleError("snapshot handle already committed or aborted")
        incoming = self._incoming_prefix(h.community_id, h.server_id, h.transfer_id)
        server_prefix = self._server_prefix(h.community_id, h.server_id)
        async with (
            self._client_factory() as client,
            self._publishing_snapshot(h.community_id, h.server_id) as new_prefix,
        ):
            staged = await client.list_objects(incoming)
            if not staged:
                # A concurrent delete's prune deletes ``incoming/`` with the rest of
                # the working set, so an empty staging prefix can be that delete
                # rather than an empty transfer.
                await self._refuse_if_pruned(client, h, incoming, expected_base)
                # The "proven complete" gate (Section 4.1): an empty staging area is
                # not a publishable transfer.
                raise IncompleteTransferError("no staged objects to publish")
            # Content-integrity gate: walk the staged ``.mca`` region
            # bodies for structural corruption BEFORE the pointer flip, mirroring the
            # fs adapter's create gate. On corruption, clean the staging prefix
            # (mirroring abort) and raise; the pointer is never flipped, so the prior
            # snapshot is retained (last-known-good). The object backend has no
            # local working-set tree, so each region is checked from its object body
            # one at a time (bounded per-member). One region rule set on every
            # source: a 26.x world's unpadded tail is not a tear, and the
            # byte-precise check still catches realistic tears.
            # This read and the copy below run outside the server lock, so the same
            # prune can delete the staged objects under them.
            async with self._refusing_pruned_staging(
                client, h, incoming, expected_base
            ):
                report = await self._check_staged_regions(client, incoming, staged)
            if not report.healthy:
                await _delete_prefix(client, incoming)
                self._release_staging(incoming)
                h.consumed = True
                raise IntegrityCheckError(report)
            # Materialize the staged objects into a fresh snapshot prefix BEFORE the
            # lock: the copy is the publish's long pole (minutes for a
            # big world) and touches nothing live, so it must not hold the per-server
            # lock and block every in-place edit for that long.
            async with self._refusing_pruned_staging(
                client, h, incoming, expected_base
            ):
                await self._copy_into_snapshot(client, new_prefix, incoming, staged)
            # Take the server lock for the stale re-check, the
            # missing-region prior read, the generation bump, and the pointer flip —
            # the same lock an in-place edit takes for its bump+mutate. Holding it
            # across these steps closes the upload-window clobber: no other publish,
            # edit or restore can land between the commit's re-check and its pointer
            # flip. The bulk copy ran before the lock and the old-prefix GC runs after
            # it; only the bump + atomic flip (+ the gates that must be atomic with the
            # flip) are inside.
            async with self._server_lock(h.community_id, h.server_id):
                if expected_base is not None:
                    current = await self._read_generation(client, server_prefix)
                    if current != expected_base:
                        # The store diverged from the guard's base during the upload
                        # window: another publish, a restore, an at-rest edit or a
                        # prune landed after the pre-stream guard passed.
                        # Discard the staging AND the copied
                        # (never-pointed-at) snapshot prefix exactly as the other
                        # refusal paths do (the prior ``current`` keeps the newer
                        # copy, no bump) and raise so the edge maps it to 409.
                        await _delete_prefix(client, new_prefix)
                        await _delete_prefix(client, incoming)
                        self._release_staging(incoming)
                        h.consumed = True
                        # A moved generation with no pointer is the unambiguous
                        # prune signature: every other mover (a publish,
                        # a restore, an edit) leaves the pointer in place, and only a
                        # concurrent delete/prune advances the generation while
                        # deleting it. Raise the distinct subclass so the edge
                        # names the concurrent delete instead of "generation
                        # advanced"; the Worker re-bases on next start either way.
                        if await self._read_pointer(client, server_prefix) is None:
                            raise PrunedStoreError(expected_base, current)
                        raise StaleGenerationError(expected_base, current)
                # Missing-region gate: the structural check above only
                # sees objects that EXIST — a vanished region object would publish
                # silently and MC would regenerate the chunks. Compare the staged
                # region-object names against the prior snapshot's per region-bearing
                # directory and refuse when a dimension that still has regions lost
                # SOME of them (partial loss). A full-dimension delete (all regions
                # gone) is allowed; first publish (no pointer) has no prior set, so
                # nothing is flagged. Name-only — no bodies. ``restore_backup`` does
                # not run this gate: a restore is an operator-chosen
                # rollback to a complete backup, which legitimately holds fewer
                # regions than the world it replaces.
                prior_prefix = await self._read_pointer(client, server_prefix)
                if prior_prefix is not None:
                    prior_objs = await client.list_objects(prior_prefix)
                    missing = compare_region_name_sets(
                        _region_names_by_dir(incoming, staged),
                        _region_names_by_dir(prior_prefix, prior_objs),
                    )
                    if not missing.complete:
                        await _delete_prefix(client, new_prefix)
                        await _delete_prefix(client, incoming)
                        self._release_staging(incoming)
                        h.consumed = True
                        raise MissingRegionsError(missing)
                # The publisher fence, immediately before the flip:
                # the caller's view can change while the copy above stalls.
                if publisher_fence is not None and not await publisher_fence():
                    await _delete_prefix(client, new_prefix)
                    await _delete_prefix(client, incoming)
                    self._release_staging(incoming)
                    h.consumed = True
                    raise PublisherFencedError(
                        "the publisher fence refused the publish"
                    )
                # Bump the working-set generation and record the
                # publishing Worker in ONE atomic marker, with the base
                # it declared. Every authoritative publish that
                # replaces ``current/`` bumps it — a snapshot commit here and a
                # backup restore — so a same-worker scratch never
                # wrongly skips the post-publish hydrate. Bumped BEFORE the flip, as
                # a restore and an edit are: a flip that lands, its
                # answer lost included, is then never live at the old generation. A
                # flip that fails leaves the prior world one generation ahead, and
                # the copied snapshot to the sweep, as it may be live.
                generation = await self._bump_generation(
                    client, server_prefix, publisher, declared_base, new_prefix
                )
                old_prefix = await self._flip_pointer(
                    client, h.community_id, h.server_id, new_prefix
                )
            # Reclaim the staging prefix and the superseded snapshot prefix AFTER the
            # lock: no edit can observe the old prefix once the flip is
            # published (edits re-read the pointer under the lock), so this is safe
            # outside the lock. It MUST stay INSIDE the client context, though, or the
            # GC runs on a closed client and the aioboto3 backend lazily opens a fresh
            # aiohttp ClientSession/connector that nothing closes — one leaked per
            # publish.
            await self._gc_after_flip(client, incoming, old_prefix, new_prefix)
        # Release the staging lease so a later sweep is not blocked by a now-dead
        # handle.
        self._release_staging(incoming)
        h.consumed = True
        return generation

    @asynccontextmanager
    async def _refusing_pruned_staging(
        self,
        client: S3Client,
        h: _ObjectSnapshotHandle,
        incoming: str,
        expected_base: int | None,
    ) -> AsyncIterator[None]:
        """Name a lock-free step's vanished staging as the delete that removed it.

        A :class:`NotFoundError` from a step that reads the staged objects becomes
        :class:`PrunedStoreError` when a prune ran; any other missing
        object propagates unchanged.
        """

        try:
            yield
        except NotFoundError:
            await self._refuse_if_pruned(client, h, incoming, expected_base)
            raise

    async def _refuse_if_pruned(
        self,
        client: S3Client,
        h: _ObjectSnapshotHandle,
        incoming: str,
        expected_base: int | None,
    ) -> None:
        """Raise :class:`PrunedStoreError` if a prune ran since ``expected_base``.

        The prune signature of the commit re-check: the
        generation moved and no pointer is left. Read under the server lock the
        prune holds for its whole run, so a prune in flight is observed either
        complete or not at all. The prune already deleted the staged objects, so
        the staging lease is released and the handle is consumed, and the edge
        answers without an abort. ``expected_base=None`` never matches.
        """

        if expected_base is None:
            return
        server_prefix = self._server_prefix(h.community_id, h.server_id)
        async with self._server_lock(h.community_id, h.server_id):
            current = await self._read_generation(client, server_prefix)
            pruned = (
                current != expected_base
                and await self._read_pointer(client, server_prefix) is None
            )
        if not pruned:
            return
        self._release_staging(incoming)
        h.consumed = True
        raise PrunedStoreError(expected_base, current)

    async def abort_snapshot(self, handle: SnapshotHandle) -> None:
        h = _as_object_handle(handle)
        incoming = self._incoming_prefix(h.community_id, h.server_id, h.transfer_id)
        async with self._client_factory() as client:
            await _delete_prefix(client, incoming)
        self._release_staging(incoming)
        h.consumed = True

    async def current_generation(
        self, community_id: CommunityId, server_id: ServerId
    ) -> int:
        # Read the counter ``commit_snapshot`` bumps. No marker (never
        # published) -> generation 0.
        server_prefix = self._server_prefix(community_id, server_id)
        async with self._client_factory() as client:
            return await self._read_generation(client, server_prefix)

    async def settled_generation(
        self, community_id: CommunityId, server_id: ServerId
    ) -> int:
        async with self._server_lock(community_id, server_id):
            return await self.current_generation(community_id, server_id)

    async def settled_stamp(
        self, community_id: CommunityId, server_id: ServerId
    ) -> GenerationStamp:
        server_prefix = self._server_prefix(community_id, server_id)
        async with self._server_lock(community_id, server_id):
            async with self._client_factory() as client:
                stamp = await self._read_marker(client, server_prefix)
                live = await self._read_pointer(client, server_prefix)
        return replace(
            stamp, flipped=stamp.snapshot is not None and stamp.snapshot == live
        )

    async def current_publisher(
        self, community_id: CommunityId, server_id: ServerId
    ) -> str | None:
        # Read the publisher the marker records: a Worker id or an API sentinel.
        server_prefix = self._server_prefix(community_id, server_id)
        async with self._client_factory() as client:
            return await self._read_publisher(client, server_prefix)

    async def check_current_health(
        self, community_id: CommunityId, server_id: ServerId
    ) -> WorkingSetReport | None:
        # The one-shot sweep's snapshot fsck is fs-only: it walks a
        # local working-set directory, which the object backend does
        # not materialize. The authoritative-create/restore gates ARE wired on this
        # adapter, but the read-only sweep fsck stays fs-only, so nothing
        # here is examined. Return ``None`` — "not examined" — never a healthy
        # report, which the sweep would count as a scanned, clean snapshot.
        del community_id, server_id
        return None

    async def prune_to_final_snapshot(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        *,
        fence: ExclusionFence | None = None,
    ) -> None:
        # The DeleteServer reclaim path: pack the live snapshot into a
        # single retained ``final.tar.gz`` object at the server prefix, then drop the
        # working-set objects (snapshots/, incoming/, versions/) plus the pointer,
        # advancing the generation marker rather than deleting it.
        # ``backups/`` is left untouched — the caller prunes archives through its own
        # seam.
        #
        # Hold the per-server lock for the entire prune: this
        # serializes against ``commit_snapshot`` which takes the same lock, so a
        # late commit cannot land while the prune is removing the working-set
        # objects and advancing the generation marker.
        async with self._server_lock(community_id, server_id):
            server_prefix = self._server_prefix(community_id, server_id)
            async with self._client_factory() as client:
                snapshot_prefix = await self._read_pointer(client, server_prefix)
                if snapshot_prefix is not None:
                    objs = sorted(
                        await client.list_objects(snapshot_prefix),
                        key=lambda o: o.key,
                    )
                    # Build the self-contained tar.gz to local scratch (gzip streams,
                    # so the bodies are not all held at once), then upload it as one
                    # object. The upload makes ``final.tar.gz`` appear atomically
                    # BEFORE any working-set object is deleted, so a pack/upload
                    # failure leaves the working set intact and the error propagates
                    # (fail-closed).
                    spool = await _create_spool(".final.", ".tar.gz")
                    member: str | None = None

                    def _packing(name: str) -> None:
                        nonlocal member
                        member = name

                    try:
                        try:
                            await _write_backup_targz(
                                client, snapshot_prefix, objs, spool, on_member=_packing
                            )
                        except Exception as exc:
                            # The delete refuses until the pack succeeds, and a file
                            # the store cannot serve keeps refusing it: the log names
                            # the file.
                            _LOG.warning(
                                "packing the final snapshot of a server being deleted "
                                "stopped at %r: %s; its working set is kept",
                                member,
                                exc,
                                extra={"server_id": str(server_id.value)},
                            )
                            raise
                        await client.upload_multipart(
                            server_prefix + "final.tar.gz", _file_parts(spool)
                        )
                    finally:
                        await _discard_spool(spool, raise_fault=False)
                    # The caller's exclusion fence, after the slow
                    # pack and before the first write that removes or advances
                    # anything: a refusal leaves a prune that failed after its pack.
                    if fence is not None:
                        await fence()
                    # Advance the generation BEFORE the pointer goes:
                    # this is where the prune guarantees it never lowers the store
                    # generation. DeleteServer commits the row delete only AFTER this
                    # prune, so a failed commit leaves a live row on this store; had
                    # the marker gone, its generation would read 0 and the next publish
                    # would mint one at or below what a Worker still holds, whose start
                    # would then skip the hydrate and boot that stale scratch.
                    # Advancing it, rather than carrying it forward unchanged, also
                    # keeps a late commit whose guard read the pre-prune generation
                    # failing its re-check, since the prune replaced the
                    # published world. Bumped before the pointer delete so a crash
                    # between the two re-packs and bumps again on retry (still
                    # monotonic) rather than leaving a pointer-less store at the old
                    # value.
                    #
                    # The bump carries the current publisher forward: while the
                    # pointer may still survive (the delete below fails, or the process
                    # dies first), the row and the live working set survive too, and
                    # only that publisher claim keeps the publish-time guard refusing a
                    # stale different-publisher upload — whose commit re-check would
                    # otherwise pass against the advanced generation and overwrite the
                    # live set. It is dropped once the pointer is gone (below).
                    await self._bump_generation(
                        client,
                        server_prefix,
                        await self._read_publisher(client, server_prefix),
                    )
                    # Invalidate the pointer FIRST, the instant final.tar.gz is
                    # durable: it is the one marker that says the working set is still
                    # live and re-packable. A crash after this point leaves no pointer,
                    # so a retried delete reads ``snapshot_prefix is None`` and takes
                    # the GC-only branch below — it never re-lists a half-deleted
                    # prefix and overwrites the good final.tar.gz with an
                    # empty/partial pack.
                    await client.delete_object(server_prefix + _POINTER)
                elif fence is not None:
                    # Nothing to pack: the fence comes before the GC.
                    await fence()
                # The final archive is durable and the pointer is gone (or nothing was
                # published); reclaim the remaining working-set objects. The
                # generation marker stays (see the bump above). Idempotent: a retry
                # that found no pointer arrives here directly and completes the GC
                # without re-packing.
                await _delete_prefix(client, server_prefix + "snapshots/")
                await _delete_prefix(client, server_prefix + "incoming/")
                await _delete_prefix(client, server_prefix + "versions/")
                if snapshot_prefix is None:
                    # The GC-only branch ADVANCES the generation too,
                    # with no publisher now that the pointer is gone: a server that
                    # never published lands here on its first delete, and an upload
                    # whose guard read its generation must still fail the commit
                    # re-check, or that first publish lands on a server being
                    # deleted. A retry advances it again, which never lowers it.
                    await self._bump_generation(client, server_prefix, None)
                    return
                # With the pointer gone, drop the publisher claim: no Worker produced
                # the pruned (empty) store, so a surviving row's next publish — whose
                # base is the 0 an empty hydrate reports — must not be refused as a
                # different-publisher stale publish. The generation is rewritten
                # unchanged, never lowered; nothing is written when no claim
                # is recorded.
                stamp = await self._read_marker(client, server_prefix)
                if stamp.publisher is not None:
                    await client.put_object(
                        server_prefix + _GENERATION, str(stamp.generation).encode()
                    )

    async def _check_staged_regions(
        self,
        client: S3Client,
        staged_prefix: str,
        staged: list[S3Object],
    ) -> WorkingSetReport:
        """Structurally fsck the staged ``.mca`` region objects.

        The object backend has no local working-set tree for
        :func:`check_working_set` to walk, so each ``.mca`` object is fetched and
        checked from its body one at a time — bounded per-member, never the whole
        working set at once. Returns
        a :class:`WorkingSetReport` whose ``corrupt`` list names the staged member
        of each structurally torn region (paths relative to ``staged_prefix``). See
        :func:`check_region_bytes`.
        """

        scanned = 0
        corrupt: list[RegionFinding] = []
        for name, obj in _named(staged, staged_prefix, "region check"):
            if not name.endswith(".mca"):
                continue
            scanned += 1
            data = await _read_all(client, obj.key)
            finding = check_region_bytes(name, data)
            if finding is not None:
                corrupt.append(finding)
        return WorkingSetReport(scanned=scanned, corrupt=corrupt)

    @asynccontextmanager
    async def _publishing_snapshot(
        self, community_id: CommunityId, server_id: ServerId
    ) -> AsyncIterator[str]:
        """Mint a fresh snapshot prefix and keep it registered until exit.

        The sweep keeps a registered prefix, so a publish enters this
        before its first write and holds it across its copy and its pointer flip,
        however long they take. Async only so it can share an ``async with`` with
        the client it is used beside.
        """

        new_prefix = self._snapshot_prefix(
            community_id, server_id, _ESCAPED_SNAPSHOT_TAG + SnapshotId.new().value
        )
        self._register_publish(new_prefix)
        try:
            yield new_prefix
        finally:
            self._release_publish(new_prefix)

    async def _copy_into_snapshot(
        self,
        client: S3Client,
        new_prefix: str,
        staged_prefix: str,
        staged: list[S3Object],
    ) -> None:
        """Materialize the staged objects under ``new_prefix``.

        The bulk copy (minutes for a big world) touches NOTHING live -- it only
        writes a new, not-yet-pointed-at prefix -- so it runs BEFORE the per-server
        lock to keep the lock's critical section short. ``new_prefix``
        comes from :meth:`_publishing_snapshot`, which keeps the sweep off it until
        the flip.

        A failed copy removes what it already copied before the error propagates:
        a concurrent prune can delete ``snapshots/`` before an in-flight copy lands
        and ``incoming/`` before the next one, which would otherwise strand the
        landed objects for the pruned server. The removal is best
        effort; if it fails too, the sweep reclaims the never-pointed-at prefix.
        """

        self._seam.reach(PublishPhase.AFTER_STAGE)

        try:
            # Staging and the new prefix both escape, so the key below one is the
            # key below the other.
            for obj in staged:
                rest = obj.key[len(staged_prefix) :]
                await client.copy_object(obj.key, new_prefix + rest)
        except Exception:
            try:
                await _delete_prefix(client, new_prefix)
            except Exception:
                _LOG.warning(
                    "could not remove the partial snapshot copy %s; the sweep "
                    "reclaims it",
                    new_prefix,
                    exc_info=True,
                )
            raise

        self._seam.reach(PublishPhase.AFTER_MOVE)

    async def _flip_pointer(
        self,
        client: S3Client,
        community_id: CommunityId,
        server_id: ServerId,
        new_prefix: str,
    ) -> str | None:
        """Atomically flip the pointer onto ``new_prefix`` (the publish's atomic step).

        MUST run under the per-server lock so the flip is atomic with
        the commit's stale re-check and so an in-place edit -- which re-reads the
        pointer under the SAME lock -- observes either the pre- or post-flip prefix,
        never a torn state. Returns the superseded prefix for the post-lock GC.
        """

        server_prefix = self._server_prefix(community_id, server_id)
        old_prefix = await self._read_pointer(client, server_prefix)
        await self._write_pointer(client, server_prefix, new_prefix)
        return old_prefix

    async def _write_pointer(
        self, client: S3Client, server_prefix: str, new_prefix: str
    ) -> None:
        # The single atomic step: overwrite the one pointer object. After it returns
        # the pointer references either the old or the new prefix, never a partial.
        await client.put_object(
            server_prefix + _POINTER,
            json.dumps({"snapshot": new_prefix}).encode(),
        )

        self._seam.reach(PublishPhase.AFTER_FLIP)

    async def _raise_restore_flip_failure(
        self,
        client: S3Client,
        server_prefix: str,
        new_prefix: str,
        failure: Exception,
        report: WorkingSetReport,
    ) -> NoReturn:
        """Raise a restore's failed pointer write as what it did.

        The write may have landed before it failed (a lost response). Re-read the
        pointer, briefly retrying: naming ``new_prefix`` it published, so raise
        :class:`RestorePartiallyPublishedError`; naming anything else it did not,
        so re-raise ``failure``. With no read answering, raise
        :class:`RestorePublicationUnknownError`.
        """

        delay = _FLIP_CONFIRM_BACKOFF_S
        for attempt in range(_FLIP_CONFIRM_ATTEMPTS):
            try:
                live = await self._read_pointer(client, server_prefix)
            except Exception:
                _LOG.warning(
                    "confirming a restore's pointer write failed (attempt %d)",
                    attempt + 1,
                    exc_info=True,
                )
                if attempt + 1 < _FLIP_CONFIRM_ATTEMPTS:
                    await asyncio.sleep(delay)
                    delay *= 2
                continue
            if live == new_prefix:
                raise RestorePartiallyPublishedError(failure, report) from failure
            raise failure
        raise RestorePublicationUnknownError(failure, report) from failure

    async def _gc_after_flip(
        self,
        client: S3Client,
        staged_prefix: str,
        old_prefix: str | None,
        new_prefix: str,
    ) -> None:
        """Reclaim the staging prefix and the superseded snapshot prefix.

        A commit and a restore run it AFTER releasing the per-server lock to keep
        the lock's critical section short. This is safe because every in-place
        edit re-reads the pointer UNDER the lock, after the flip, so once the
        flip is published no edit can still observe ``old_prefix`` -- the only
        readers of ``old_prefix`` left are active hydrate streams, which hold a lease
        and are skipped here (Section 4.3). A leased old prefix
        is left for the next sweep to reclaim once the reader releases.

        Best-effort: the flip already published ``new_prefix``, so a
        failure here, a store outage or a refusal the object client lets through,
        cannot undo or fail that publish. It is logged and the
        leftovers stay for :meth:`sweep`, which reclaims every ``incoming/`` object
        and every snapshot prefix the pointer does not name. Raising instead
        reported a published restore as failed, losing what it had published.
        """

        try:
            await _delete_prefix(client, staged_prefix)
            if (
                old_prefix is not None
                and old_prefix != new_prefix
                and not self._is_leased(old_prefix)
            ):
                await _delete_prefix(client, old_prefix)
        except Exception:
            _LOG.warning(
                "post-publish cleanup of %s failed; the sweep reclaims it",
                staged_prefix,
                exc_info=True,
            )

    async def put_jar(self, stream: ByteStream) -> JarKey:
        # Spool to local scratch, hashing as we go, then PUT under the content key.
        # Identical bytes land on the same key (idempotent dedup, Section 3.2).
        hasher = hashlib.sha256()
        spool = await _spool_stream(stream, ".jar.", ".tmp", hasher=hasher)
        try:
            key = JarKey(hasher.hexdigest())
            async with self._client_factory() as client:
                if await client.head_object(self._jar_key(key)) is None:
                    await client.upload_multipart(
                        self._jar_key(key), _file_parts(spool)
                    )
            return key
        finally:
            await _discard_spool(spool, raise_fault=False)

    async def has_jar(self, key: JarKey) -> bool:
        async with self._client_factory() as client:
            return await client.head_object(self._jar_key(key)) is not None

    def open_jar(self, key: JarKey) -> ByteStream:
        return self._jar_gen(key)

    async def _jar_gen(self, key: JarKey) -> AsyncIterator[bytes]:
        async with self._client_factory() as client:
            if await client.head_object(self._jar_key(key)) is None:
                raise NotFoundError(f"jar not found: {key.sha256}")
            async with aclosing(await client.get_object(self._jar_key(key))) as body:
                async for chunk in body:
                    yield chunk

    async def jar_pool_stats(self) -> JarPoolStats:
        # One prefix scan over the content-addressed ``jars/`` namespace (Section
        # 2 as a key scheme); each object's size comes back with the listing.
        async with self._client_factory() as client:
            objs = await client.list_objects(KeyNamespace.JARS)
        return JarPoolStats(count=len(objs), total_bytes=sum(obj.size for obj in objs))

    async def list_jars(self) -> list[JarPoolEntry]:
        # Same ``jars/`` prefix scan as jar_pool_stats; each object's size + mtime
        # come back with the listing, the GC's reference-diff + safety-window input.
        # The content key is the basename with the ``.jar`` suffix stripped.
        async with self._client_factory() as client:
            objs = await client.list_objects(KeyNamespace.JARS)
        return [
            JarPoolEntry(
                key=JarKey(
                    obj.key.removeprefix(KeyNamespace.JARS).removesuffix(".jar")
                ),
                size_bytes=obj.size,
                modified_at=obj.last_modified,
            )
            for obj in objs
        ]

    async def delete_jar(self, key: JarKey) -> None:
        # delete_object is idempotent (no error if absent), matching the Port.
        async with self._client_factory() as client:
            await client.delete_object(self._jar_key(key))

    async def create_backup_from_current(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey | None = None,
    ) -> BackupKey:
        if key is None:
            key = BackupKey(uuid.uuid4().hex)
        async with self._client_factory() as client:
            # Lease the live snapshot for the duration of the integrity check + pack
            # so a concurrent publish cannot GC the prefix mid-operation.
            snapshot_prefix = await self._lease_live_snapshot(
                client, community_id, server_id
            )
            try:
                objs = sorted(
                    await client.list_objects(snapshot_prefix), key=lambda o: o.key
                )
                # Content-integrity gate: never archive a known-corrupt
                # world, mirroring the fs adapter. Walk the live snapshot's
                # ``.mca`` region bodies BEFORE writing the archive; any corrupt
                # region refuses the backup and no ``.tar.gz`` object is uploaded
                # (fail-closed). The one region rule set tolerates the unpadded
                # tail a snapshot may legitimately hold.
                report = await self._check_staged_regions(client, snapshot_prefix, objs)
                if not report.healthy:
                    raise IntegrityCheckError(report)
                # Build the self-contained tar.gz to local scratch (gzip streams, so
                # the bodies are not all held at once), then upload it as one object.
                spool = await _create_spool(".backup.", ".tar.gz")
                try:
                    await _write_backup_targz(
                        client,
                        snapshot_prefix,
                        objs,
                        spool,
                        self._max_restore_bytes,
                        self._max_backup_entries,
                    )
                    await client.upload_multipart(
                        self._backup_key(community_id, server_id, key),
                        _file_parts(spool),
                    )
                finally:
                    await _discard_spool(spool, raise_fault=False)
            finally:
                self._release_lease(snapshot_prefix)
        return key

    async def list_backups(
        self, community_id: CommunityId, server_id: ServerId
    ) -> list[BackupKey]:
        prefix = self._server_prefix(community_id, server_id) + "backups/"
        async with self._client_factory() as client:
            objs = await client.list_objects(prefix)
        keys = []
        for obj in sorted(objs, key=lambda o: o.key):
            name = obj.key[len(prefix) :]
            if name.endswith(".tar.gz"):
                keys.append(BackupKey(name[: -len(".tar.gz")]))
        return keys

    async def list_backup_entries(
        self, community_id: CommunityId, server_id: ServerId
    ) -> list[BackupEntry]:
        # The listing ``list_backups`` takes; each object's ``LastModified``
        # comes back with it.
        prefix = self._server_prefix(community_id, server_id) + "backups/"
        async with self._client_factory() as client:
            objs = await client.list_objects(prefix)
        return [
            BackupEntry(
                key=BackupKey(obj.key[len(prefix) : -len(".tar.gz")]),
                modified_at=obj.last_modified,
            )
            for obj in sorted(objs, key=lambda o: o.key)
            if obj.key.endswith(".tar.gz")
        ]

    async def record_kept_backup(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey | None
    ) -> None:
        # One PUT replaces the record whole.
        record = self._server_prefix(community_id, server_id) + KEPT_BACKUP_RECORD
        async with self._client_factory() as client:
            await client.put_object(record, _format_kept_backup(key))

    async def list_stored_servers(self) -> list[StoredServer]:
        # The listing the sweep takes, grouped by server prefix; a server's
        # record is read only when the listing holds one.
        found: list[StoredServer] = []
        async with self._client_factory() as client:
            objs = await client.list_objects(KeyNamespace.COMMUNITIES)
            for server_prefix, keys in sorted(_group_by_server(objs).items()):
                _namespace, community, servers, server, _ = server_prefix.split("/")
                scope = _stored_server_scope(community, server)
                if servers != "servers" or scope is None:
                    continue
                record = server_prefix + KEPT_BACKUP_RECORD
                kept = None
                if record in keys:
                    kept = _parse_kept_backup(await _read_all(client, record))
                found.append(StoredServer(*scope, kept=kept))
        return found

    async def restore_backup(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey,
        *,
        force: bool = False,
        fence: ExclusionFence | None = None,
        check_properties: PropertiesCheck | None = None,
    ) -> WorkingSetReport:
        backup_key = self._backup_key(community_id, server_id, key)
        transfer_id = f"restore-{key.value}-{uuid.uuid4().hex}"
        incoming = self._incoming_prefix(community_id, server_id, transfer_id)
        # A restore stages under incoming/ exactly like a snapshot, so pin it with
        # the same active-staging lease for the life of the operation.
        self._register_staging(incoming)
        try:
            async with (
                self._client_factory() as client,
                self._publishing_snapshot(community_id, server_id) as new_prefix,
            ):
                declared = await client.head_object(backup_key)
                if declared is None:
                    raise NotFoundError(f"backup not found: {key.value}")
                # Stage the extracted archive under the incoming prefix, then publish
                # it through the same pointer-flip path as a snapshot (Section 4.1).
                spool = await _spool_object(client, backup_key, ".restore.", ".tar.gz")
                try:
                    # A body that ended cleanly short of what HEAD declared is one
                    # observation that cannot tell damage from a bad minute — the
                    # readability probe re-reads to decide. Restore
                    # reads once, so it refuses as an outage instead of letting the
                    # extraction below condemn the archive. Past this
                    # check every declared byte is in the spool, so an archive that
                    # will not extract is a verdict about its bytes.
                    with _translating_io_faults():
                        delivered = (await asyncio.to_thread(spool.stat)).st_size
                    if delivered < declared:
                        raise ObjectStoreUnavailableError(
                            f"object store delivered {delivered} of the {declared} "
                            f"declared bytes of {backup_key}"
                        )
                    # Single sequential pass: open the gzip spool
                    # ONCE, read it forward, and upload each member as it is
                    # encountered, never re-decompressing the stream per member.
                    budget = _RestoreBudget(self._max_restore_bytes)
                    # A backup stored before the generation-marker name was
                    # reserved can carry root members at it; they are left out
                    # rather than refused, so it stays restorable.
                    dropped: list[str] = []
                    async with aclosing(
                        _archive_file_member_streams(spool, budget, dropped=dropped)
                    ) as members:
                        async for name, parts in members:
                            await client.upload_multipart(_key(incoming, name), parts)
                    if dropped:
                        _LOG.warning(
                            "restore of backup %s dropped %d archive member(s) at "
                            "the reserved generation-marker name .mcsd_generation*",
                            key.value,
                            len(dropped),
                        )
                    staged = await client.list_objects(incoming)
                    # Restore-direction integrity gate, mirroring the fs
                    # adapter: walk the staged ``.mca`` region bodies for
                    # structural corruption BEFORE publishing into the live snapshot.
                    # By default (``force=False``) a corrupt restore is refused — the
                    # staging is cleaned (the except below) and IntegrityCheckError is
                    # raised, so the prior snapshot is left untouched
                    # (last-known-good). With ``force=True`` the operator override
                    # publishes anyway (better a deliberate corrupt restore than no
                    # restore). The report is returned either way so the use case can
                    # quarantine + audit a forced corrupt restore. The one region rule
                    # set tolerates the unpadded tail a backup of an unpadded
                    # snapshot holds.
                    report = await self._check_staged_regions(client, incoming, staged)
                    if not report.healthy and not force:
                        raise IntegrityCheckError(report)
                    if check_properties is not None:
                        # The caller judges the root server.properties it
                        # rewrites once this publishes, before anything is.
                        await check_properties(
                            await _staged_properties(client, incoming, staged)
                        )
                    # Materialize the staged objects into a fresh snapshot prefix
                    # BEFORE the lock: the copy touches nothing live, so
                    # it must not hold the per-server lock and block edits for its
                    # duration.
                    await self._copy_into_snapshot(client, new_prefix, incoming, staged)
                    # Bump + flip under the server lock, serializing with
                    # a concurrent snapshot commit's generation re-check so the restore
                    # cannot interleave with the commit's pointer flip.
                    async with self._server_lock(community_id, server_id):
                        # The caller's exclusion fence, before the
                        # bump: the copy above ran without this lock. A refusal
                        # leaves the copied snapshot to the sweep, as any failure
                        # before the flip does.
                        if fence is not None:
                            await fence()
                        # Bump the generation on this authoritative publish,
                        # mirroring the fs adapter: a restore replaces
                        # ``current/`` like a snapshot commit, so it MUST advance the
                        # store generation or a same-worker scratch with held == store
                        # skips the hydrate on the next start and boots the
                        # PRE-restore world. The bump also has the commit refuse
                        # an upload already in flight, and the sentinel publisher
                        # (RESTORE_PUBLISHER) has the publish-time guard refuse a
                        # later publish on an older base, unless its Worker is the
                        # assigned one and does not await a hydrate. Bumped BEFORE
                        # the flip: no Worker holds the restored world, so a flip
                        # without
                        # its bump is that same rollback, while a bump whose flip fails
                        # only makes holders hydrate the prior world again.
                        server_prefix = self._server_prefix(community_id, server_id)
                        await self._bump_generation(
                            client, server_prefix, RESTORE_PUBLISHER
                        )
                        # Unlike a commit, no generation is re-checked before the
                        # flip. A server delete's prune, which deletes
                        # ``snapshots/`` and ``incoming/``, cannot land after the
                        # copy above: RestoreBackup and DeleteServer hold the
                        # per-server lifecycle lock across their whole storage call,
                        # and each confirms it in its fence.
                        old_prefix = await self._read_pointer(client, server_prefix)
                        try:
                            await self._write_pointer(client, server_prefix, new_prefix)
                        except Exception as exc:
                            # The write may have landed (a lost response). The
                            # copied snapshot is left in place either way: it may be
                            # live, and the sweep reclaims it if it is not.
                            await self._raise_restore_flip_failure(
                                client, server_prefix, new_prefix, exc, report
                            )
                    # Reclaim the staging + superseded prefixes after the lock.
                    await self._gc_after_flip(client, incoming, old_prefix, new_prefix)
                    return report
                except BaseException:
                    # Best-effort: the error on its way out may be a
                    # publication, which a cleanup outage must never replace. The
                    # sweep reclaims whatever staging is left.
                    try:
                        await _delete_prefix(client, incoming)
                    except Exception:
                        _LOG.warning(
                            "removing a failed restore's staging %s failed; the "
                            "sweep reclaims it",
                            incoming,
                            exc_info=True,
                        )
                    raise
                finally:
                    # Never fatal: after the flip the restore has
                    # published, and before it an error is already on its way
                    # out, so a spool that cannot be removed is logged, not raised.
                    await _discard_spool(spool, raise_fault=False)
        finally:
            self._release_staging(incoming)

    async def check_backup_health(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> WorkingSetReport:
        # The one-shot sweep's per-backup probe. It answers the question a
        # confirmed-exists ``HEAD`` never could: can the stored archive still be
        # produced end to end? An unproducible one raises ArchiveUnreadableError,
        # which is a verdict about the bytes, not about the world inside them.
        #
        # Bytes the store can produce can still hold nothing a restore can stage:
        # a member escaping the prefix, members inflating past the
        # decompressed-size cap, or an archive that does not read to its end.
        # So the read that proves the archive is spooled, and the
        # spool is walked the way restore walks it —
        # ArchiveUnreadableError / ArchiveTooLargeError, as restore. The walk
        # checks each ``.mca`` member as the restore gate checks a staged region,
        # and the report of that check is returned.
        # The spool is local disk, not the store: a transient fault on it is the
        # fs errno policy's StorageUnavailableError, raised past the short-body
        # classifier so it can never condemn the archive.
        backup_key = self._backup_key(community_id, server_id, key)
        async with self._client_factory() as client:
            declared = await client.head_object(backup_key)
            if declared is None:
                raise NotFoundError(f"backup not found: {key.value}")
            spool = await _create_spool(".fsck.", ".tar.gz")
            try:
                probe = await self._probe_archive(client, backup_key, declared, spool)
                if probe.ended_at is not None:
                    probe = await self._reprobe_short_body(
                        client, backup_key, declared, probe.ended_at, spool
                    )
                if probe.defect is not None:
                    raise ArchiveUnreadableError(
                        f"backup archive {key.value} could not be read back: "
                        f"{probe.defect}"
                    )
                with _translating_io_faults():
                    report = await _check_restorable_members(
                        spool, self._max_restore_bytes
                    )
            except BaseException:
                # The pending error, not a cleanup fault, is what the caller sees.
                await _discard_spool(spool, raise_fault=False)
                raise
            await _discard_spool(spool, raise_fault=True)
        return report

    async def _probe_archive(
        self, client: S3Client, backup_key: str, declared: int, spool: Path
    ) -> _ArchiveProbe:
        """Stream the stored archive once, proving it can be produced.

        Reads the SAME object the download/restore path reads, checking both that
        the store delivers exactly the ``declared`` bytes its ``HEAD`` promised and
        that those bytes decompress to a well-formed gzip end. The decompressed
        output is discarded as it is produced, nothing is buffered whole, and the
        bytes read are written to ``spool`` (replacing what an earlier read left
        there) for the member walk that follows a sound read. A
        local fault on the spool raises ``StorageUnavailableError`` — the base, not
        the ``ObjectStoreUnavailableError`` caught below — so it never reaches the
        short-body classification.

        The decompressed bytes count toward the restore cap, and a stream past it
        raises ``ArchiveTooLargeError`` as soon as a part takes it there. Each part
        is decompressed on a worker thread: one part of a gzip bomb can inflate to
        the whole cap.
        """

        gzip_probe = GzipReadProbe(self._max_restore_bytes)
        read = 0
        try:
            with _translating_io_faults():
                async with (
                    _writing_off_loop(spool) as out,
                    aclosing(await client.get_object(backup_key)) as body,
                ):
                    async for chunk in body:
                        read += len(chunk)
                        await asyncio.to_thread(gzip_probe.feed, chunk)
                        await out.write(chunk)
            if read < declared:
                # A body that simply STOPPED early, with no transport error — some
                # store/proxy combination can end the response cleanly. This is the
                # same observation as a teardown ("the body ended at ``read``") and
                # is just as unable, on one attempt, to tell damage from a store
                # having a bad minute. So it takes the same path: report where the
                # body ended and let the re-read decide. Treating it as a verdict
                # here would be an unexplained asymmetry with the teardown branch.
                return _ArchiveProbe(ended_at=read)
            if read > declared:
                # More bytes than HEAD promised is not "ended early" and no re-read
                # can make it consistent: the store is contradicting itself.
                raise ArchiveUnreadableError(
                    f"the store delivered {read} bytes, past the {declared} declared"
                )
            gzip_probe.finish()
        except ObjectStoreUnavailableError as exc:
            # Keep the transport error so the caller can chain to it: this is the
            # only place the root cause of a failed read still exists.
            return _ArchiveProbe(ended_at=read, cause=exc)
        except ArchiveUnreadableError as exc:
            # A content verdict: these bytes do not decompress. It may come from the
            # very first chunk (a bad gzip header) or from the trailer after the full
            # declared length was delivered — either way the store handed us bytes
            # and they are not a readable archive, so re-reading the same object
            # cannot change the answer and this is decided on the first attempt.
            return _ArchiveProbe(defect=str(exc))
        return _ArchiveProbe()

    async def _reprobe_short_body(
        self,
        client: S3Client,
        backup_key: str,
        declared: int,
        first_end: int,
        spool: Path,
    ) -> _ArchiveProbe:
        """Classify a body that ended short of its declared length.

        A single short read cannot tell "this object's bytes are damaged" from
        "the store is having a bad minute" — both end the body early. Damage is
        persistent, so the read is repeated once, and the two reads decide:

        * **The re-read completes** — the archive is healthy (or carries whatever
          content verdict the full read reached). The store just produced every
          declared byte, which a damaged object cannot do; the first stop was a
          blip.
        * **Both reads ended short, each after delivering bytes** — the archive is
          unreadable, and the reported end is the MAXIMUM of the two stop points.
          They need not agree: a connection torn down with an RST rather than a
          graceful close discards whatever was still in flight, a timing-dependent
          few MB, so two reads of one damaged body stop at different offsets. An
          RST only ever loses bytes, never invents them, so neither read got past
          the cut and the further one is the better estimate of it.
        * **Neither read delivered a byte** — the archive is unreadable.
          The store answered ``HEAD`` for this object moments earlier, and a store
          that is down fails there first, so an object it reproducibly serves
          nothing of is dead rather than an outage. An outage ends the
          integrity sweep's pass, so calling it one would stop every pass on
          this object. A half-up backend can mislabel an intact archive this way;
          the verdict is re-derived on every probe, so a later complete read
          clears it.
        * **One read ended short after delivering bytes, the other delivered
          none** — an availability failure. The empty read never reached the body
          and says nothing about where this object's bytes end, so it cannot
          corroborate the short one: that leaves one observation of the body —
          exactly the ambiguity the re-read exists to resolve. Condemning on it
          would mark a backup unreadable because the store went down mid-read.

        The extra read is paid only on the failure path.
        """

        # Let a momentary fault clear before re-reading, so a blip has the chance to
        # come back as a complete read rather than a second short one.
        await asyncio.sleep(_REPROBE_BACKOFF_S)
        second = await self._probe_archive(client, backup_key, declared, spool)
        if second.ended_at is None:
            return second
        # Both delivered bytes, or neither did: only a mixed pair is an outage.
        if (first_end > 0) == (second.ended_at > 0):
            return _ArchiveProbe(
                defect=(
                    f"the store cannot deliver the body past "
                    f"{max(first_end, second.ended_at)} of the {declared} declared "
                    f"bytes (the reads ended at {first_end} and {second.ended_at})"
                )
            )
        # Chain to the transport error the re-read failed with, so the traceback the
        # sweep logs reaches the actual cause instead of stopping at this summary.
        # ``None`` when the body ended on a clean EOF (no error to chain), which is
        # the one case where there is nothing further to show.
        raise ObjectStoreUnavailableError(
            f"object store could not serve the body of {backup_key}: it ended at "
            f"{first_end} then {second.ended_at} of {declared} declared bytes"
        ) from second.cause

    async def delete_backup(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> None:
        async with self._client_factory() as client:
            await client.delete_object(self._backup_key(community_id, server_id, key))

    def open_backup(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey,
        *,
        byte_range: tuple[int, int] | None = None,
    ) -> ByteStream:
        return self._backup_gen(community_id, server_id, key, byte_range)

    async def _backup_gen(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey,
        byte_range: tuple[int, int] | None,
    ) -> AsyncIterator[bytes]:
        backup_key = self._backup_key(community_id, server_id, key)
        # The exit is shielded: a download disconnected while a read is pending
        # unwinds through it inside a cancelled scope.
        async with shielded_exit(self._client_factory()) as client:
            # Stream the stored archive object verbatim (no recompression): the
            # object is already a self-contained tar.gz. A byte_range
            # becomes a ranged GET, so the tail of a multi-GB archive never pulls
            # the head across the network.
            #
            # No head_object pre-check: ``get_object`` already
            # translates a missing object into NotFoundError at request initiation
            # — on this generator's FIRST iteration, where the ``open_backup``
            # first-iteration contract expects the miss.
            async with aclosing(
                await client.get_object(backup_key, byte_range)
            ) as body:
                async for chunk in body:
                    yield chunk

    async def put_backup(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        stream: ByteStream,
        key: BackupKey | None = None,
    ) -> BackupKey:
        # Store the uploaded archive bytes verbatim under the provided (or fresh) key
        # (the caller already validated the archive). A single multipart upload makes
        # the new object appear atomically, so a partial upload never lists as a
        # backup.
        if key is None:
            key = BackupKey(uuid.uuid4().hex)
        async with self._client_factory() as client:
            await client.upload_multipart(
                self._backup_key(community_id, server_id, key), stream
            )
        return key

    async def backup_size(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> int:
        backup_key = self._backup_key(community_id, server_id, key)
        async with self._client_factory() as client:
            size = await client.head_object(backup_key)
        if size is None:
            raise NotFoundError(f"backup not found: {key.value}")
        return size

    async def read_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        # Lease the live snapshot so a concurrent publish's post-flip GC cannot
        # delete the resolved prefix between resolve and get_object,
        # mirroring open_file_stream's lease discipline.
        sub = self._safe_subkey(rel_path)
        async with self._client_factory() as client:
            snapshot_prefix = await self._lease_live_snapshot(
                client, community_id, server_id
            )
            try:
                key = _key(snapshot_prefix, sub)
                size = await client.head_object(key)
                if size is None:
                    raise NotFoundError(f"file not found: {rel_path.value!r}")
                return await _read_capped(client, key, size, max_bytes, rel_path.value)
            finally:
                self._release_lease(snapshot_prefix)

    def open_file_stream(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> ByteStream:
        # The per-file analogue of open_hydrate_source: a streamed
        # GET of one object so a large single-file download never buffers the
        # whole object in RAM. The live snapshot prefix is resolved and the
        # active-reader lease taken on the FIRST iteration, mirroring the hydrate
        # stream: a stream opened but never iterated never pins a prefix, and the
        # leased prefix is exactly the one the object is read out of (Section
        # 4.3).
        sub = self._safe_subkey(rel_path)
        return self._file_stream_gen(community_id, server_id, sub, rel_path)

    async def _file_stream_gen(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        sub: str,
        rel_path: RelPath,
    ) -> AsyncIterator[bytes]:
        # The lease is released after the body and the client are closed, so
        # nothing this stream opened outlives it.
        snapshot_prefix: str | None = None
        try:
            async with shielded_exit(self._client_factory()) as client:
                snapshot_prefix = await self._lease_live_snapshot(
                    client, community_id, server_id
                )
                key = _key(snapshot_prefix, sub)
                if await client.head_object(key) is None:
                    raise NotFoundError(f"file not found: {rel_path.value!r}")
                async with aclosing(await client.get_object(key)) as body:
                    async for chunk in body:
                        yield chunk
        finally:
            if snapshot_prefix is not None:
                self._release_lease(snapshot_prefix)

    async def list_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> list[DirEntry]:
        sub = self._safe_subkey(rel_path)
        dir_suffix = sub + "/" if sub else ""
        async with self._client_factory() as client:
            server_prefix = self._server_prefix(community_id, server_id)
            # A never-snapshotted server has an empty working set, not a missing
            # one: list it as empty rather than raising, mirroring the data
            # plane's JAR-only hydrate posture for the unpublished state.
            if await self._read_pointer(client, server_prefix) is None:
                return []
            # Lease the live snapshot so a concurrent publish's post-flip GC cannot
            # delete the resolved prefix between resolve and list,
            # mirroring open_file_stream's lease discipline.
            snapshot_prefix = await self._lease_live_snapshot(
                client, community_id, server_id
            )
            try:
                objs = await client.list_level(_key(snapshot_prefix, dir_suffix))
            finally:
                self._release_lease(snapshot_prefix)
        if not objs and sub:
            # A prefix with no members is an empty (non-existent) directory; the
            # root (sub == "") always lists, even when empty.
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        return _entries_at_level(objs, snapshot_prefix, dir_suffix)

    async def subtree_extent(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        max_depth: int,
    ) -> SubtreeExtent:
        # One prefix listing of every key below the directory, not
        # one listing per directory: a key is the whole path of a member, so its
        # own components give the deepest directory and its length the longest
        # path. A ``.dir`` marker is no directory level, but it is
        # a name the move carries, 5 bytes past its directory, which every later
        # hydrate, snapshot and restore holds as a file, so its length counts.
        # Measured as the fs walk measures, no further than
        # ``max_depth`` components, each path as its key holds it.
        sub = self._safe_subkey(rel_path)
        dir_suffix = sub + "/" if sub else ""
        async with self._client_factory() as client:
            server_prefix = self._server_prefix(community_id, server_id)
            if await self._read_pointer(client, server_prefix) is None:
                prefix, objs = dir_suffix, []
            else:
                snapshot_prefix = await self._lease_live_snapshot(
                    client, community_id, server_id
                )
                prefix = _key(snapshot_prefix, dir_suffix)
                try:
                    objs = await client.list_objects(prefix)
                finally:
                    self._release_lease(snapshot_prefix)
        if not _lists_a_file(objs) and sub:
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        depth = longest = 0
        for below, _obj in _named(objs, prefix, "listing"):
            depth = max(depth, min(below.count("/"), max_depth))
            longest = max(longest, key_bytes("/".join(below.split("/")[:max_depth])))
        return SubtreeExtent(depth=depth, longest=longest)

    async def path_exists(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> bool:
        # There are no symlinks in an object store, so the Port's "the dirent
        # itself, not what it points at" rule has nothing to disambiguate here: a
        # name is occupied by an object at that key, or by a directory prefix that
        # has members (the ``.dir`` marker among them).
        sub = self._safe_subkey(rel_path)
        async with self._client_factory() as client:
            server_prefix = self._server_prefix(community_id, server_id)
            if await self._read_pointer(client, server_prefix) is None:
                # Nothing published -> nothing occupies any name but the root.
                return not sub
            if not sub:
                return True
            # Lease the live snapshot so a concurrent publish's post-flip GC
            # cannot delete the resolved prefix mid-probe.
            snapshot_prefix = await self._lease_live_snapshot(
                client, community_id, server_id
            )
            try:
                key = _key(snapshot_prefix, sub)
                if await client.head_object(key) is not None:
                    return True
                return await _holds_a_key(client, key + "/")
            finally:
                self._release_lease(snapshot_prefix)

    @asynccontextmanager
    async def open_search_view(
        self, community_id: CommunityId, server_id: ServerId
    ) -> AsyncIterator[SearchView]:
        # One client, one lease and one listing for the whole search: a client a call
        # took most of its time, some 20 ms a file.
        async with shielded_exit(self._client_factory()) as client:
            server_prefix = self._server_prefix(community_id, server_id)
            if await self._read_pointer(client, server_prefix) is None:
                yield _ObjectSearchView(self, client, "", {"": {}})
                return
            snapshot_prefix = await self._lease_live_snapshot(
                client, community_id, server_id
            )
            try:
                objs = await client.list_objects(_key(snapshot_prefix, ""))
                # In a thread: over the keys of a large web map it takes a second.
                tree = await asyncio.to_thread(_entries_by_dir, objs, snapshot_prefix)
                yield _ObjectSearchView(self, client, snapshot_prefix, tree)
            finally:
                self._release_lease(snapshot_prefix)

    def open_working_set_view(
        self, community_id: CommunityId, server_id: ServerId
    ) -> AbstractAsyncContextManager[WorkingSetView]:
        return _ObjectWorkingSetView(self, community_id, server_id)

    async def write_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        data: bytes | BinaryIO,
        *,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        sub = self._safe_subkey(rel_path)
        # The working-set root (an empty rel_path, e.g. the file route's default
        # ``path="."``) names a directory, not a file; refuse it rather than
        # writing a bogus empty-suffix object onto the snapshot prefix.
        if not sub:
            raise PathTraversalError("rel_path must name a file, not the root")
        async with self._client_factory() as client:
            server_prefix = self._server_prefix(community_id, server_id)
            # Read the live pointer and run every precondition that depends on it
            # INSIDE the server lock: the pointed-at prefix is a
            # concurrent commit's flip + GC target, so reading it outside the lock
            # would let the commit flip the pointer and delete the old prefix, after
            # which this edit would PUT under the GC'd prefix and flip the pointer
            # BACK to it -- total world loss. This is the same lock the commit's
            # re-check + bump + flip takes, so an edit cannot interleave with it.
            async with self._server_lock(community_id, server_id):
                snapshot_prefix = await self._read_pointer(client, server_prefix)
                if snapshot_prefix is None:
                    # A never-snapshotted server has no live prefix to edit in
                    # place. Initialize the first published version containing
                    # just this file through the same pointer-flip publish path a
                    # snapshot uses. The caller already holds the lock, so
                    # ``_publish_initial`` does NOT re-acquire it.
                    await self._publish_initial(
                        client, community_id, server_id, sub, data
                    )
                    return
                key = _key(snapshot_prefix, sub)
                # Refuse to overwrite a directory with file bytes: a
                # ``config`` write where ``config/...`` objects exist would create a
                # file/prefix collision. The fs backend raises IsADirectoryError here;
                # match it with the invalid-path refusal.
                if await _holds_a_key(client, key + "/"):
                    raise PathIsADirectoryError(
                        f"rel_path names a directory, not a file: {rel_path.value!r}"
                    )
                # A file at a parent's name is in the way.
                await _refuse_file_in_the_way(
                    client, snapshot_prefix, sub.rpartition("/")[0], rel_path
                )
                # Capture the prior version BEFORE overwriting (Section 4.4/5).
                versions = self._versions_prefix(community_id, server_id, rel_path)
                replaces = await client.head_object(key) is not None
                captures = replaces and keep_version
                captured = False
                if captures:
                    captured = await self._keep_prior_version(
                        client, community_id, server_id, rel_path, key, origin
                    )
                else:
                    self._pending_versions.pop(versions, None)
                self._seam.reach(PublishPhase.AFTER_VERSION_CAPTURE)
                # Bump the generation on this authoritative edit: an
                # in-place write replaces the published world just like a
                # snapshot/restore, so it advances the store generation and stamps the
                # API_EDIT_PUBLISHER sentinel — otherwise a same-worker scratch with
                # held == store skips the post-edit hydrate and its stale
                # snapshot clobbers the edit. Bumped BEFORE the PUT: a
                # failure after the PUT may leave the new bytes live, and they must
                # never be live at the old generation.
                await self._bump_generation(client, server_prefix, API_EDIT_PUBLISHER)
                # PUT the new object, then re-write the pointer so the published state
                # stays named explicitly; the pointer PUT is the atomic point
                # (Section 4.4).
                if not replaces:
                    await _forget_removed_folder(client, key)
                await _put_file(client, key, data)
                self._seam.reach(PublishPhase.AFTER_FILE_TEMP_WRITE)
                await client.put_object(
                    self._pointer_key(community_id, server_id),
                    json.dumps({"snapshot": snapshot_prefix}).encode(),
                )
                # Succeeded: the version it kept records a change that landed.
                self._pending_versions.pop(versions, None)
                if captured:
                    await self._prune_after_edit(
                        client, community_id, server_id, rel_path
                    )
                elif captures:
                    _log_damaged_content_not_kept(server_id, rel_path)

    async def _publish_initial(
        self,
        client: S3Client,
        community_id: CommunityId,
        server_id: ServerId,
        sub: str,
        data: bytes | BinaryIO,
    ) -> None:
        """Publish the first version of a never-snapshotted server.

        Stage just ``sub`` under a fresh ``incoming/`` prefix, then publish it
        through the copy/flip/GC phases — the same pointer-flip path a snapshot
        commit uses. The staging prefix is pinned with an active-staging lease for
        the life of the operation so a concurrent sweep does not GC it.

        The CALLER (``write_file``) already holds the per-server lock
        — it took the lock before the never-snapshotted pointer read that routes
        here — so this single-file publish runs entirely under that lock and does NOT
        re-acquire it (``asyncio.Lock`` is not reentrant).
        """

        incoming = self._incoming_prefix(community_id, server_id, uuid.uuid4().hex)
        self._register_staging(incoming)
        try:
            async with self._publishing_snapshot(community_id, server_id) as new_prefix:
                await _put_file(client, _key(incoming, sub), data)
                staged = await client.list_objects(incoming)
                await self._copy_into_snapshot(client, new_prefix, incoming, staged)
                # The first published version of a never-snapshotted server is still an
                # authoritative edit: bump past generation 0 and stamp the
                # API_EDIT_PUBLISHER sentinel so the same staleness reasoning applies.
                # Bumped BEFORE the flip, as every edit is.
                await self._bump_generation(
                    client,
                    self._server_prefix(community_id, server_id),
                    API_EDIT_PUBLISHER,
                )
                old_prefix = await self._flip_pointer(
                    client, community_id, server_id, new_prefix
                )
                await self._gc_after_flip(client, incoming, old_prefix, new_prefix)
        except BaseException:
            await _delete_prefix(client, incoming)
            raise
        finally:
            self._release_staging(incoming)

    async def delete_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        sub = self._safe_subkey(rel_path)
        async with self._client_factory() as client:
            # Read the live pointer and check the precondition INSIDE the server
            # lock: the pointed-at prefix is a concurrent commit's flip +
            # GC target, so reading it outside the lock would delete from -- and bump
            # over -- a prefix the commit then flips away and GCs. Same lock the
            # commit's re-check + bump + flip takes.
            async with self._server_lock(community_id, server_id):
                snapshot_prefix = await self._live_snapshot_prefix(
                    client, community_id, server_id
                )
                key = _key(snapshot_prefix, sub)
                versions = self._versions_prefix(community_id, server_id, rel_path)
                if await client.head_object(key) is None:
                    self._pending_versions.pop(versions, None)
                    raise NotFoundError(f"file not found: {rel_path.value!r}")
                # Capture the content BEFORE removing it (Section 5), so a delete is
                # reversible by rollback exactly like an overwrite is.
                captured = False
                if keep_version:
                    captured = await self._keep_prior_version(
                        client, community_id, server_id, rel_path, key, origin
                    )
                else:
                    self._pending_versions.pop(versions, None)
                self._seam.reach(PublishPhase.AFTER_VERSION_CAPTURE)
                # Authoritative edit -> bump the generation, before the
                # mutation.
                await self._bump_generation(
                    client,
                    self._server_prefix(community_id, server_id),
                    API_EDIT_PUBLISHER,
                )
                await client.delete_object(key)
                # Re-write the pointer so the published state stays named explicitly,
                # mirroring write_file's post-mutation pointer rewrite (Section 4.4).
                await client.put_object(
                    self._pointer_key(community_id, server_id),
                    json.dumps({"snapshot": snapshot_prefix}).encode(),
                )
                # Succeeded: the version it kept records a change that landed.
                self._pending_versions.pop(versions, None)
                if keep_version and not captured:
                    _log_damaged_content_not_kept(server_id, rel_path)
                await self._prune_after_edit(client, community_id, server_id, rel_path)

    async def delete_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        sub = self._safe_subkey(rel_path)
        dir_suffix = sub + "/" if sub else ""
        async with self._client_factory() as client:
            # No per-file version capture (Port contract): whole-subtree recovery
            # is the backups' job (Section 3.3). Delete every object under the dir
            # prefix, then re-write the pointer to keep the state named explicitly.
            # Read the live pointer and check the precondition INSIDE the server
            # lock: the pointed-at prefix is a concurrent commit's flip +
            # GC target, so reading it outside the lock would delete from -- and bump
            # over -- a prefix the commit then flips away and GCs. Same lock the
            # commit's re-check + bump + flip takes.
            async with self._server_lock(community_id, server_id):
                snapshot_prefix = await self._live_snapshot_prefix(
                    client, community_id, server_id
                )
                objs = await client.list_objects(_key(snapshot_prefix, dir_suffix))
                if not _lists_a_file(objs):
                    raise NotFoundError(f"directory not found: {rel_path.value!r}")
                # Authoritative edit -> bump the generation, before the
                # mutation.
                await self._bump_generation(
                    client,
                    self._server_prefix(community_id, server_id),
                    API_EDIT_PUBLISHER,
                )
                # Per-object delete loop — not crash-atomic.
                for obj in objs:
                    await client.delete_object(obj.key)
                await client.put_object(
                    self._pointer_key(community_id, server_id),
                    json.dumps({"snapshot": snapshot_prefix}).encode(),
                )

    async def rename_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        from_sub = self._safe_subkey(from_path)
        to_sub = self._safe_subkey(to_path)
        async with self._client_factory() as client:
            # No version capture (Port contract): a rename changes
            # only the name, not the content. Copy + delete atomically under the
            # server lock.
            async with self._server_lock(community_id, server_id):
                snapshot_prefix = await self._live_snapshot_prefix(
                    client, community_id, server_id
                )
                src_key = _key(snapshot_prefix, from_sub)
                dst_key = _key(snapshot_prefix, to_sub)
                if await client.head_object(src_key) is None:
                    raise NotFoundError(f"file not found: {from_path.value!r}")
                # A directory already at the destination is in the way: the copy
                # would put a file key beside its prefix, where
                # fs refuses the rename with EISDIR. The same 409 as fs.
                if await _holds_a_key(client, dst_key + "/"):
                    raise PathOccupiedError(
                        f"rel_path {to_path.value!r} is blocked by an existing entry"
                    )
                # So is a file at a parent's name.
                await _refuse_file_in_the_way(
                    client, snapshot_prefix, to_sub.rpartition("/")[0], to_path
                )
                # Authoritative edit -> bump the generation, before the
                # mutation.
                await self._bump_generation(
                    client,
                    self._server_prefix(community_id, server_id),
                    API_EDIT_PUBLISHER,
                )
                # A file there is replaced, so no folder was removed there.
                if await client.head_object(dst_key) is None:
                    await _forget_removed_folder(client, dst_key)
                await client.copy_object(src_key, dst_key)
                await client.delete_object(src_key)
                await client.put_object(
                    self._pointer_key(community_id, server_id),
                    json.dumps({"snapshot": snapshot_prefix}).encode(),
                )

    async def rename_dir(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        from_sub = self._safe_subkey(from_path)
        to_sub = self._safe_subkey(to_path)
        from_suffix = from_sub + "/" if from_sub else ""
        to_suffix = to_sub + "/" if to_sub else ""
        async with self._client_factory() as client:
            # No per-file version capture (Port contract): whole-subtree recovery
            # is the backups' job (Section 3.3). Copy every object to the new
            # prefix, delete the originals, then re-write the pointer.
            # Read the live pointer INSIDE the server lock.
            async with self._server_lock(community_id, server_id):
                snapshot_prefix = await self._live_snapshot_prefix(
                    client, community_id, server_id
                )
                src_dir = _key(snapshot_prefix, from_suffix)
                dst_dir = _key(snapshot_prefix, to_suffix)
                objs = await client.list_objects(src_dir)
                if not _lists_a_file(objs):
                    raise NotFoundError(f"directory not found: {from_path.value!r}")
                # A file at the destination's name or a parent's is in the way.
                await _refuse_file_in_the_way(client, snapshot_prefix, to_sub, to_path)
                # So is a directory at the destination, empty or not:
                # the copy loop would merge the source into it.
                if await _holds_a_key(client, dst_dir):
                    raise PathOccupiedError(
                        f"rel_path {to_path.value!r} is blocked by an existing entry"
                    )
                # Authoritative edit -> bump the generation, before the
                # mutation.
                await self._bump_generation(
                    client,
                    self._server_prefix(community_id, server_id),
                    API_EDIT_PUBLISHER,
                )
                # Per-object copy+delete loop — not crash-atomic.
                for obj in objs:
                    if obj.key.endswith("/"):
                        # :func:`_forget_removed_folder` left it: no file's key.
                        continue
                    dst_key = dst_dir + obj.key[len(src_dir) :]
                    await _forget_removed_folder(client, dst_key)
                    await client.copy_object(obj.key, dst_key)
                for obj in objs:
                    await client.delete_object(obj.key)
                await client.put_object(
                    self._pointer_key(community_id, server_id),
                    json.dumps({"snapshot": snapshot_prefix}).encode(),
                )

    async def make_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        sub = self._safe_subkey(rel_path)
        if not sub:
            # Root path — the root always exists; writing a marker here would
            # produce a ``//.dir`` key whose hydrate tar member ``/.dir`` the
            # Worker's hydrate unpack (``safeRel``) rejects as absolute.
            return
        # Write a zero-byte marker object so the empty directory is visible in
        # listings. The marker is filtered out by ``_entries_at_level``
        # so it never appears as a file entry.
        async with self._client_factory() as client:
            server_prefix = self._server_prefix(community_id, server_id)
            async with self._server_lock(community_id, server_id):
                snapshot_prefix = await self._live_snapshot_prefix(
                    client, community_id, server_id
                )
                # A file at the name or a parent's is in the way.
                await _refuse_file_in_the_way(client, snapshot_prefix, sub, rel_path)
                # Bumped before the marker lands.
                await self._bump_generation(client, server_prefix, API_EDIT_PUBLISHER)
                marker_key = _key(snapshot_prefix, sub) + "/" + _DIR_MARKER
                await client.put_object(marker_key, b"")

    async def _keep_prior_version(
        self,
        client: S3Client,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        source_key: str,
        origin: VersionOrigin | None,
    ) -> bool:
        """Capture ``source_key`` as the file's newest version before an edit
        changes it, marked pending from before the copy until that edit succeeds,
        then record ``origin`` beside it when one is given (Section 5).

        A pending version that is still the newest, with the file still equal to
        it, was kept by an edit that failed before it changed anything, and
        records no change. It is removed before this capture, so repeating a
        failed edit adds no version to the bounded ring, and the edit that lands
        has its own id, and so date, and origin. Every other version records a
        change that landed, and stays.

        Returns False, having kept nothing, when the store answered the copy with
        a fault of its own: SeaweedFS answers so for an object that lost a chunk,
        and no repeat copies it. The edit then goes on without the version. It
        changes nothing before its generation bump, which reads and writes the
        store, so a store that answers faults because it is out fails the edit
        there, with the file as it was. A copy that got no answer at all is an
        outage, and fails here.
        """

        versions = self._versions_prefix(community_id, server_id, rel_path)
        pending = self._pending_versions.get(versions)
        if (
            pending is not None
            and await self._matches_newest_version(client, versions, source_key)
            == versions + pending
        ):
            # The origin first, so a fault between the two leaves no sidecar
            # without its version (Section 5).
            await client.delete_object(versions + pending + VERSION_ORIGIN_SUFFIX)
            await client.delete_object(versions + pending)
        # The mark moves on only after the compare and any removal, so a capture
        # that fails at either leaves it to the next one; and before the copy, so
        # a copy that lands but gets no answer is marked.
        version_id = _new_version_id()
        self._pending_versions[versions] = version_id
        version_key = versions + version_id
        try:
            await client.copy_object(source_key, version_key)
        except ObjectStoreUnreachableError:
            raise
        except ObjectStoreUnavailableError:
            # Taken for a copy that did not land, as SeaweedFS's for a lost chunk
            # does not, so nothing is marked.
            self._pending_versions.pop(versions, None)
            return False
        if origin is not None:
            await client.put_object(
                version_key + VERSION_ORIGIN_SUFFIX, encode_version_origin(origin)
            )
        return True

    @staticmethod
    def _ring_members(objs: list[S3Object], versions_prefix: str) -> list[S3Object]:
        """Filter to objects whose tail matches the version-id format.

        Child-ring objects (``versions/config/paper.yml/<id>``) share
        the same prefix scan as the parent ring (``versions/config/``)
        and must be excluded.
        """

        return sorted(
            (o for o in objs if is_version_ring_member(o.key[len(versions_prefix) :])),
            key=lambda o: o.key,
        )

    async def _prune_versions(self, client: S3Client, versions: str) -> None:
        listed = await client.list_objects(versions)
        keys = {obj.key for obj in listed}
        objs = self._ring_members(listed, versions)
        excess = len(objs) - self._version_retention
        for obj in objs[:excess] if excess > 0 else []:
            # The origin first, so a fault between the two leaves no sidecar
            # without its version (Section 5).
            if obj.key + VERSION_ORIGIN_SUFFIX in keys:
                await client.delete_object(obj.key + VERSION_ORIGIN_SUFFIX)
            await client.delete_object(obj.key)

    async def _prune_after_edit(
        self,
        client: S3Client,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
    ) -> None:
        """Prune the file's version ring once its edit has landed.

        Not inside the capture: an edit that fails before it lands must evict no
        version, since the oldest may be the one a rollback restores, and the
        repeat must still find it. Best-effort, as the post-publish cleanup is:
        the edit is already published, so a failure here, an outage
        or a refusal, is logged rather than raised over it, and the
        ring stays over its size until a later edit of the file prunes it.
        """

        versions = self._versions_prefix(community_id, server_id, rel_path)
        try:
            await self._prune_versions(client, versions)
        except Exception:
            _LOG.warning(
                "pruning the versions under %s failed; a later edit of the file "
                "prunes them",
                versions,
                exc_info=True,
            )

    async def retain_file_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
    ) -> VersionId | None:
        # Retain the current authoritative object as a version unless it already
        # equals the newest retained version: a running edit snapshots
        # the frozen authoritative copy before each edit, and without this dedup
        # repeated edits to one file would push identical copies into the bounded
        # ring and evict distinct at-rest versions.
        #
        # The pointer read + head + dedup + copy must run under the per-server
        # lock: without it, a concurrent snapshot commit can flip the pointer and
        # GC the old prefix between resolve and copy.
        sub = self._safe_subkey(rel_path)
        async with self._client_factory() as client:
            async with self._server_lock(community_id, server_id):
                snapshot_prefix = await self._read_pointer(
                    client, self._server_prefix(community_id, server_id)
                )
                if snapshot_prefix is None:
                    return None  # never-published server: nothing to retain
                key = _key(snapshot_prefix, sub)
                if await client.head_object(key) is None:
                    return None  # no authoritative copy yet: nothing to retain
                versions = self._versions_prefix(community_id, server_id, rel_path)
                if (
                    await self._matches_newest_version(client, versions, key)
                    is not None
                ):
                    return None  # unchanged since the newest retained version
                version_id = _new_version_id()
                await client.copy_object(key, versions + version_id)
                await self._prune_versions(client, versions)
                return VersionId(version_id)

    async def record_file_version_origin(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        origin: VersionOrigin,
    ) -> None:
        version_key = (
            self._versions_prefix(community_id, server_id, rel_path) + version_id.value
        )
        async with self._client_factory() as client:
            # Only beside a version still in this file's ring, checked under the
            # lock the prune takes, so no sidecar outlives its version (Section 5):
            # one the prune removed (at retention 0, the retain's own) or one this
            # file never held gets none.
            async with self._server_lock(community_id, server_id):
                if await client.head_object(version_key) is None:
                    return
                await client.put_object(
                    version_key + VERSION_ORIGIN_SUFFIX, encode_version_origin(origin)
                )

    async def _matches_newest_version(
        self, client: S3Client, versions: str, source_key: str
    ) -> str | None:
        """The key of the newest retained version under ``versions`` if
        ``source_key`` equals it, else None.

        Compares by size first (a cheap HEAD reject), then by SHA-256 of the
        streamed bodies so two large identical objects are hashed independently
        rather than both held in memory.
        """

        objs = self._ring_members(await client.list_objects(versions), versions)
        if not objs:
            return None
        newest = objs[-1].key  # ids are time-ordered (_new_version_id)
        source_size = await client.head_object(source_key)
        if source_size is None or source_size != objs[-1].size:
            return None
        if await _stream_sha256(client, source_key) != await _stream_sha256(
            client, newest
        ):
            return None
        return newest

    async def list_file_versions(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> list[FileVersion]:
        versions = self._versions_prefix(community_id, server_id, rel_path)
        async with self._client_factory() as client:
            listed = await client.list_objects(versions)
            keys = {obj.key for obj in listed}
            # Newest-first (Section 3.5); ids are time-ordered (_new_version_id).
            objs = list(reversed(self._ring_members(listed, versions)))
            # Only the sidecars the listing shows are read, all at once. Every
            # read ends before a failure propagates, so none outlives the client.
            sidecars = [
                obj.key + VERSION_ORIGIN_SUFFIX
                for obj in objs
                if obj.key + VERSION_ORIGIN_SUFFIX in keys
            ]
            read = await asyncio.gather(
                *(_read_version_origin(client, key) for key in sidecars),
                return_exceptions=True,
            )
        origins: dict[str, VersionOrigin | None] = {}
        for key, result in zip(sidecars, read, strict=True):
            if isinstance(result, BaseException):
                raise result
            origins[key] = result
        return [
            FileVersion(
                version_id=VersionId(obj.key[len(versions) :]),
                size=obj.size,
                origin=origins.get(obj.key + VERSION_ORIGIN_SUFFIX),
            )
            for obj in objs
        ]

    async def read_file_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        versions = self._versions_prefix(community_id, server_id, rel_path)
        key = versions + version_id.value
        async with self._client_factory() as client:
            size = await client.head_object(key)
            if size is None:
                raise NotFoundError(f"version not found: {version_id.value}")
            return await _read_capped(client, key, size, max_bytes, version_id.value)

    async def rollback_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        *,
        origin: VersionOrigin | None = None,
    ) -> None:
        # Rollback = write_file of the old content, so the pre-rollback content is
        # itself retained and rollback is reversible (Section 3.5).
        old = await self.read_file_version(
            community_id, server_id, rel_path, version_id
        )
        await self.write_file(community_id, server_id, rel_path, old, origin=origin)


def _as_object_handle(handle: SnapshotHandle) -> _ObjectSnapshotHandle:
    if not isinstance(handle, _ObjectSnapshotHandle):
        raise SnapshotHandleError("handle was not issued by this adapter")
    return handle


def _new_version_id() -> str:
    """A chronologically sortable, collision-resistant version id (Section 5).

    Same scheme as the fs adapter: a zero-padded nanosecond timestamp so
    lexicographic order equals creation order, with a short random suffix to
    de-collide ids minted in the same nanosecond.
    """

    return f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"


def _log_damaged_content_not_kept(server_id: ServerId, rel_path: RelPath) -> None:
    """Say that a landed edit kept no version of the content it replaced, because
    the store answered its copy with a fault (``_keep_prior_version``)."""

    _LOG.warning(
        "the old content of %r on server %s is not in its file history: the store "
        "answered its copy with a fault while it served the rest of the edit, as "
        "it answers for an object that has lost data",
        rel_path.value,
        server_id.value,
    )


def _group_by_server(objs: list[S3Object]) -> dict[str, list[str]]:
    """Bucket listing keys by their ``communities/<cid>/servers/<sid>/`` prefix."""

    groups: dict[str, list[str]] = {}
    for obj in objs:
        parts = obj.key.split("/")
        if len(parts) < 5:
            continue
        server_prefix = "/".join(parts[:4]) + "/"
        groups.setdefault(server_prefix, []).append(obj.key)
    return groups


def _region_names_by_dir(prefix: str, objs: list[S3Object]) -> dict[Path, set[str]]:
    """Group the ``.mca`` objects under ``prefix`` by their region-bearing directory.

    Mirrors ``_region_sets_by_dir`` (``storage/integrity/region.py``), which
    groups a local tree, for the object backend: each ``*.mca`` key relative to
    ``prefix`` is bucketed by its
    parent path, yielding the same dir -> name-set shape
    :func:`compare_region_name_sets` diffs. Non-``.mca`` keys are ignored.
    """
    by_dir: dict[Path, set[str]] = {}
    for name, _obj in _named(objs, prefix, "region check"):
        if not name.endswith(".mca"):
            continue
        rel = PurePosixPath(name)
        by_dir.setdefault(Path(rel.parent), set()).add(rel.name)
    return by_dir


async def _read_capped(
    client: S3Client, key: str, size: int, max_bytes: int | None, name: str
) -> bytes:
    """Read ``key`` whole, or refuse it past ``max_bytes``.

    Its ``HEAD`` ``size`` refuses it before the ``GET``. The ``GET`` then counts
    the bytes that arrive and stops past the cap, since a write can replace the
    object between the two.
    """

    if max_bytes is None:
        return await _read_all(client, key)
    if size > max_bytes:
        raise FileTooLargeToReadError(f"{name!r} is over {max_bytes} bytes")
    chunks: list[bytes] = []
    received = 0
    async with aclosing(await client.get_object(key)) as body:
        async for chunk in body:
            received += len(chunk)
            if received > max_bytes:
                raise FileTooLargeToReadError(f"{name!r} is over {max_bytes} bytes")
            chunks.append(chunk)
    return b"".join(chunks)


async def _read_all(client: S3Client, key: str) -> bytes:
    return b"".join([chunk async for chunk in await client.get_object(key)])


async def _staged_properties(
    client: S3Client, incoming: str, staged: list[S3Object]
) -> bytes | None:
    """The bytes of the root ``server.properties`` a restore staged under
    ``incoming``, or ``None`` when it staged none. The member
    rule holds it to 4 MiB."""

    key = _key(incoming, "server.properties")
    if not any(obj.key == key for obj in staged):
        return None
    return await _read_all(client, key)


async def _read_version_origin(client: S3Client, key: str) -> VersionOrigin | None:
    """The origin in sidecar ``key``: none when it is gone or does not parse."""

    try:
        raw = await _read_all(client, key)
    except NotFoundError:
        return None
    return decode_version_origin(raw)


async def _stream_sha256(client: S3Client, key: str) -> str:
    """SHA-256 of an object, hashed over its streamed body (never buffered whole)."""

    hasher = hashlib.sha256()
    async for chunk in await client.get_object(key):
        hasher.update(chunk)
    return hasher.hexdigest()


async def _delete_prefix(client: S3Client, prefix: str) -> None:
    """Delete every object under ``prefix``. Idempotent (empty prefix is a no-op)."""

    for obj in await client.list_objects(prefix):
        await client.delete_object(obj.key)


async def _forget_removed_folder(client: S3Client, key: str) -> None:
    """Keep SeaweedFS from deleting the file about to be stored at the new ``key``.

    Its EmptyFolderCleaner removes a folder whose last key is gone, in the background
    and by its path alone, minutes later. It mostly queues a folder a second time when
    it removes a folder below it, from a second delivery of its own delete event. That
    is a race: the delivery is lost when it arrives before the folder is taken off the
    queue, so some removed folders are not queued again. A file stored at a queued path
    in between is deleted as if it were the empty folder, with nothing reported. Only
    the creation of a folder takes the path out of the queue, so an empty one is made
    there and removed before the file is stored, which keeps the file whether or not
    the folder was queued again. That creation counts only where no folder stands, and
    the emptied one can still be there, so it is removed first.

    Undocumented behaviour, read in the source of SeaweedFS 4.59 and measured on it.
    ``test_a_file_at_a_removed_folders_path_is_kept`` checks it on the live store. Any
    other S3 store takes the three requests for an empty object that comes and goes. A
    snapshot's and a restore's keys are under a prefix of their own, never used before,
    and need none of this.

    An outage or a kill between the last two requests leaves the empty folder. No file's
    key ends in ``/``, so the readers and the existence checks pass over it
    (:func:`_named`, :func:`_holds_a_key`, :meth:`S3Client.list_level`): a folder that
    holds nothing else is absent, and its parent shows what else it holds. A later
    write at ``key`` removes it, as the reclaim of the old snapshot prefix after the
    next snapshot or restore does.
    """

    folder = key + "/"
    await client.delete_object(folder)
    try:
        await client.put_object(folder, b"")
    finally:
        await client.delete_object(folder)


async def _holds_a_key(client: S3Client, folder: str) -> bool:
    """Whether the store holds a file's key below ``folder``, which ends in ``/``.

    It answers as the folder's listing does (:meth:`S3Client.list_level`), where a
    key that ends in ``/`` is no file's: :func:`_forget_removed_folder` can leave one
    at any depth, the folder's own included.
    """

    return bool(await client.list_level(folder))


def _lists_a_file(objs: list[S3Object]) -> bool:
    """Whether a prefix scan holds a file's key, as :func:`_holds_a_key` asks it."""

    return any(not obj.key.endswith("/") for obj in objs)


async def _refuse_file_in_the_way(
    client: S3Client, snapshot_prefix: str, dir_sub: str, rel_path: RelPath
) -> None:
    """Refuse a mutation that needs ``dir_sub`` as a directory where a file is.

    A name is a file or a directory, never both. Object storage has no
    directories, so a key written below a file's key would leave the name as
    both, where fs refuses with ENOTDIR or EEXIST. Each prefix of
    ``dir_sub`` that is an object raises :class:`PathOccupiedError`, as fs does.
    """

    parts = dir_sub.split("/") if dir_sub else []
    for depth in range(1, len(parts) + 1):
        key = _key(snapshot_prefix, "/".join(parts[:depth]))
        if await client.head_object(key) is not None:
            raise PathOccupiedError(
                f"rel_path {rel_path.value!r} is blocked by an existing entry"
            )


def _is_poisoned_key_suffix(suffix: str) -> bool:
    """Whether a key's suffix relative to its SNAPSHOT prefix is the legacy poisoned
    ``<snapshot>//.dir`` key.

    An older root ``make_dir`` wrote ``<snapshot>//.dir``: its snapshot-relative
    suffix starts with ``/``, so as a tar member it is the absolute ``/.dir`` and as
    a root listing entry a directory with no name. No current writer produces one,
    but already-poisoned snapshots still hold it, so every reader that turns
    snapshot keys into names skips it: hydrate, the backup and final ``tar.gz``
    writer, and the directory listing. Only a snapshot-relative
    suffix is judged here: below the root, a suffix that starts with ``/`` is a
    non-canonical key (:func:`is_canonical_name`), not this one.
    """

    return suffix.startswith("/")


def _warn_non_canonical_key(key: str, where: str) -> None:
    """Say that a legacy non-canonical snapshot key is left out."""

    _LOG.warning(
        "snapshot key %r has an empty or '.' path segment (a legacy non-canonical "
        "key ingest accepted before issue #3574); leaving it out of the %s",
        key,
        where,
    )


# A key at or below a staging prefix, or a snapshot prefix minted with the tag.
_ESCAPED_KEY = re.compile(
    re.escape(KeyNamespace.COMMUNITIES)
    + r"[^/]+/servers/[^/]+/(?:incoming/|snapshots/"
    + re.escape(_ESCAPED_SNAPSHOT_TAG)
    + ")"
)


def _escapes(key: str) -> bool:
    """Whether the names in ``key`` are escaped (:mod:`.object_key`).

    ``key`` is a key or a prefix at or below a snapshot or staging prefix. Every
    staging prefix escapes, and a snapshot prefix does when it carries the tag. A
    snapshot prefix from before the tag holds its names as they are, DEL included,
    and no name that is not UTF-8.
    """

    return _ESCAPED_KEY.match(key) is not None


def _key(prefix: str, name: str) -> str:
    """The key of ``name`` below ``prefix``, a snapshot or staging prefix or a key
    below one."""

    return prefix + (escape_key_name(name) if _escapes(prefix) else name)


def _named(objs: list[S3Object], prefix: str, where: str) -> list[tuple[str, S3Object]]:
    """Each object below ``prefix`` with the name its key holds.

    A key whose escapes are not canonical names nothing the adapter wrote, so it
    is left out of the ``where`` with a warning, as a non-canonical name is. An empty
    folder that :func:`_forget_removed_folder` left is no file, and is left out too.
    """

    named: list[tuple[str, S3Object]] = []
    for obj in objs:
        rest = obj.key[len(prefix) :]
        if obj.key.endswith("/"):
            continue
        name = unescape_key_name(rest) if _escapes(obj.key) else rest
        if name is None:
            _LOG.warning(
                "snapshot key %r is not a canonical escaped name (issue #4503); "
                "leaving it out of the %s",
                obj.key,
                where,
            )
            continue
        named.append((name, obj))
    return named


def _entries_at_level(
    objs: list[S3Object], snapshot_prefix: str, dir_suffix: str
) -> list[DirEntry]:
    """Collapse a prefix scan, or :meth:`S3Client.list_level`, into one directory
    level's entries (Section 3.4).

    ``dir_suffix`` is a name. Keys directly under its key are files; keys with a
    further ``/`` are a subdirectory, reported once with size 0 (object stores have
    no directory size). A key whose entry at this level would have an empty or
    ``.`` name is left out with a warning: a walk into that entry
    would list this level again, forever.
    """

    dir_prefix = _key(snapshot_prefix, dir_suffix)
    files: dict[str, int] = {}
    dirs: set[str] = set()
    for rest, obj in _named(objs, dir_prefix, "listing"):
        if _is_poisoned_key_suffix(obj.key[len(snapshot_prefix) :]):
            continue
        if rest == _DIR_MARKER:
            # Marker placed by make_dir — hide it from listings.
            continue
        if not is_canonical_name(rest.split("/", 1)[0]):
            _warn_non_canonical_key(obj.key, "listing")
            continue
        if "/" in rest:
            dirs.add(rest.split("/", 1)[0])
        else:
            files[rest] = obj.size
    entries = [DirEntry(name=name, is_dir=True, size=0) for name in dirs]
    entries += [
        DirEntry(name=name, is_dir=False, size=size) for name, size in files.items()
    ]
    return sorted(entries, key=lambda e: e.name)


def _entries_by_dir(
    objs: list[S3Object], snapshot_prefix: str
) -> dict[str, dict[str, DirEntry]]:
    """Every directory of a whole-snapshot scan with its entries by name.

    ``""`` is the root. Each directory has the entries that :func:`_entries_at_level`
    gives it, in one pass over the keys.
    """

    tree: dict[str, dict[str, DirEntry]] = {"": {}}
    for name, obj in _named(objs, _key(snapshot_prefix, ""), "listing"):
        if _is_poisoned_key_suffix(obj.key[len(snapshot_prefix) :]):
            continue
        parent = ""
        *dirs, leaf = name.split("/")
        for part in dirs:
            if not is_canonical_name(part):
                break
            tree[parent].setdefault(part, DirEntry(name=part, is_dir=True, size=0))
            parent = f"{parent}/{part}" if parent else part
            tree.setdefault(parent, {})
        else:
            if leaf == _DIR_MARKER:
                continue
            if is_canonical_name(leaf):
                tree[parent][leaf] = DirEntry(name=leaf, is_dir=False, size=obj.size)
                continue
        _warn_non_canonical_key(obj.key, "listing")
    return tree


async def _spool_stream(
    stream: ByteStream,
    prefix: str,
    suffix: str,
    *,
    hasher: Any | None = None,
) -> Path:
    """Spool an async byte stream to a local temp file (bounded disk), optionally
    hashing as it lands. Returns the spool path; the caller unlinks it."""

    spool = await _create_spool(prefix, suffix)
    try:
        async with _writing_off_loop(spool) as out:
            async for chunk in stream:
                if hasher is not None:
                    hasher.update(chunk)
                await out.write(chunk)
    except BaseException:
        await _discard_spool(spool, raise_fault=False)
        raise
    return spool


async def _spool_object(client: S3Client, key: str, prefix: str, suffix: str) -> Path:
    """Spool one object's body to a local temp file (bounded disk)."""

    async with aclosing(await client.get_object(key)) as body:
        return await _spool_stream(body, prefix, suffix)


async def _tar_stream_from_objects(
    client: S3Client, members: list[tuple[str, S3Object]]
) -> AsyncGenerator[bytes, None]:
    """Yield a tar of the snapshot objects, each at its name, streaming each body
    chunk-by-chunk.

    A custom streaming writer (header + padded body per member, then the two-block
    end marker) is used instead of holding any whole object: peak memory is one
    ``_CHUNK`` plus a 512-byte header, never a whole object or the working set.
    """

    blocksize = tarfile.BLOCKSIZE
    for name, obj in members:
        info = tarfile.TarInfo(name=name)
        info.size = obj.size
        yield info.tobuf(format=tarfile.GNU_FORMAT)
        written = 0
        # Closed on every exit, so an early close never leaves it open.
        async with aclosing(await client.get_object(obj.key)) as body:
            async for chunk in body:
                written += len(chunk)
                yield chunk
        remainder = written % blocksize
        if remainder:
            yield b"\0" * (blocksize - remainder)
    # The end-of-archive marker: two zero blocks.
    yield b"\0" * (blocksize * 2)


class _EndCheckedTar:
    """A tar walked through :class:`EndCheckedReader` over ``source``.

    ``source`` is the archive's decompressed bytes: a ``GzipReader`` over the
    spool for a backup, the spool itself for a snapshot. Walk the members with
    :meth:`next_member`, then read :meth:`past_end_marker` to the end. Closing it
    closes the tar and ``source``, which ``tarfile`` leaves open when handed a
    file object.

    Every byte the walk takes from ``source`` counts toward ``max_bytes``
    through a ``CappedReader``, and the walk is held to ``header_limits``:
    a backup's and a snapshot's walk alike. ``tarfile``
    is opened not to keep the members it reads (``stream=True``),
    so the walk holds one member at a time, however many.
    """

    def __init__(
        self,
        source: io.BufferedIOBase,
        *,
        max_bytes: int,
        header_limits: HeaderLimits,
    ) -> None:
        self._source = source
        try:
            self._reader = EndCheckedReader(
                CappedReader(source, max_bytes), header_limits=header_limits
            )
            self.tar = tarfile.TarFile(
                fileobj=self._reader,
                mode="r",
                tarinfo=HeaderCheckedTarInfo,
                stream=True,
            )
        except BaseException:
            source.close()
            raise
        self._members = self._reader.members(self.tar)

    def next_member(self) -> tarfile.TarInfo | None:
        """The next member, or ``None`` once the walk has ended."""

        return next(self._members, None)

    async def past_end_marker(self, jobs: _HandleJobs) -> AsyncIterator[bytes]:
        """The zeros past the end-of-archive marker, each read a job of ``jobs``.

        ``ReadError`` unless the walk stopped at the marker and only zeros follow
        it (:meth:`EndCheckedReader.read_past_end_marker`).
        """

        zeros = self._reader.read_past_end_marker()
        while (chunk := await jobs.run(next, zeros, None)) is not None:
            yield chunk

    def close(self) -> None:
        try:
            self.tar.close()
        finally:
            self._source.close()


async def _snapshot_file_members(
    spool: Path,
) -> AsyncGenerator[tuple[str, AsyncIterator[bytes]], None]:
    """Walk the spooled plain-tar snapshot once, yielding its file members.

    Yields ``(key name, chunk stream)`` for each regular-file member, the key
    name the member's without the tar root prefix (:func:`without_tar_root_prefix`).
    The caller MUST fully consume each chunk stream before advancing. A member
    at an absolute or ``..`` name, even one that stays inside the tree
    (:func:`traversal_reason`), is refused, so a hostile archive cannot place
    objects outside the server's key prefix, and so is any member at a
    non-canonical name or one the member-name rule
    refuses (:func:`member_name_reason`), as the fs ingest refuses each:
    :class:`PathTraversalError`. So is an archive that names one
    path both as a file and as a directory, a file member and another member at
    its path or below it, in either order: the store would publish
    both keys, or the file alone. The walk keeps the path of every file and
    directory member (``MemberPaths``) and looks once it has passed the last, so
    its memory grows with the member count. A link, FIFO, device or other
    member that is not a regular file or directory is refused too, as the fs
    ingest and restore refuse one.

    The walk must end at the end-of-archive marker, with only zeros after it, or
    it raises ``ReadError``: ``tarfile`` takes a header it cannot
    read, past the first, for the end of the archive, which would publish the
    members before it alone. Each member is judged as the walk reaches it, so a
    refusal can follow uploads of earlier members; the caller's abort removes
    them with the rest of the staging.

    The spool is read through restore's reader stack, the
    decompressor aside, held to the storage walks' header limits
    (``STORAGE_HEADER_LIMITS``): going past one, or a chain of extended headers
    too long for ``tarfile`` to read, is ``ReadError``. The cap is the spool's
    own length: the data plane bounds the body the spool holds, so the count
    refuses nothing more.
    """

    def _open() -> _EndCheckedTar:
        size = spool.stat().st_size
        return _EndCheckedTar(
            open(spool, "rb"), max_bytes=size, header_limits=STORAGE_HEADER_LIMITS
        )

    archive = await _acquire_off_loop(_close_abandoned, _open)
    jobs = _HandleJobs()
    paths = MemberPaths()
    try:
        while (read := await jobs.run(archive.next_member)) is not None:
            member = without_tar_root_prefix(read)
            if member is None:
                continue
            # Every member, as the fs ingest's filter judges every member. A
            # non-canonical name would become a key no listing can name.
            if (reason := traversal_reason(member)) is not None:
                raise PathTraversalError(f"tar member {member.name!r} {reason}")
            if not is_canonical_name(member.name, is_dir=member.isdir()):
                raise PathTraversalError(
                    f"tar member name is not canonical: {member.name!r}"
                )
            if (reason := member_name_reason(member)) is not None:
                raise PathTraversalError(f"tar member {member.name!r} {reason}")
            if not (member.isfile() or member.isdir()):
                raise PathTraversalError(
                    f"tar member {member.name!r} is not a regular file or directory"
                )
            paths.add(member.name, is_dir=member.isdir())
            if member.isfile():
                yield (
                    member.name,
                    _member_parts(archive.tar.extractfile(read), read.size, jobs),
                )
        # On the loop, as restore's walk sorts: a thread would not spare it, the
        # sort holds the GIL.
        if (collision := paths.collision()) is not None:
            path, below = collision
            raise PathTraversalError(
                "tar member path is named both as a file and as a directory: "
                f"{path!r}" + ("" if below is None else f" (above {below!r})")
            )
        async for _zeros in archive.past_end_marker(jobs):
            pass
    finally:
        await jobs.close(archive)


class _RestoreBudget:
    """Tally decompressed bytes across a restore's members, bounding the total.

    The running sum is checked after every chunk, so a single high-ratio member
    aborts mid-stream (:class:`ArchiveTooLargeError`) rather than being uploaded to
    staging in full first — the gzip-bomb defence. The count is over actual
    bytes read, not the forgeable member header. It is what the members hold,
    which for a sparse member includes holes nothing decompresses; the walk counts
    every byte it decompresses toward :attr:`max_bytes` on its own.
    """

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self._total = 0

    async def count(self, parts: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in parts:
            self._total += len(chunk)
            if self._total > self.max_bytes:
                raise ArchiveTooLargeError(
                    f"restore archive exceeds {self.max_bytes} decompressed bytes"
                )
            yield chunk


def _retrieve_fault(job: asyncio.Future[Any]) -> None:
    if not job.cancelled():
        job.exception()


class _HandleJobs:
    """The executor jobs using one handle, so its close follows the last.

    A cancel during a job's await does not stop the job's thread, and a close
    submitted then is not ordered after the job: it could close the handle under
    the job, and a reused fd number would send the job's I/O to an unrelated file.
    So each job is awaited shielded — a cancelled caller still gets
    ``CancelledError`` at once, while the job's future stays pending until its
    thread is done — and a close while that job is pending is chained from its
    done-callback, as ``_tar_stream`` does. That cancelled caller no
    longer observes the job's fault, so it is marked retrieved once the job
    finishes, whenever the close comes.

    The jobs run one at a time, as a handle's operations must: a job started while
    an earlier one is still running, or after the close, is refused.

    The handle is a spool's, so a fault of a job or of the awaited close is
    translated by the fs errno policy.
    """

    def __init__(self) -> None:
        self._last: asyncio.Future[Any] | None = None
        self._closed = False

    async def run[T](self, fn: Callable[..., T], *args: Any) -> T:
        if self._closed:
            raise RuntimeError("the handle's jobs are closed")
        if self._last is not None and not self._last.done():
            raise RuntimeError("an earlier job on the handle is still running")
        job: asyncio.Future[T] = asyncio.get_running_loop().run_in_executor(
            None, fn, *args
        )
        self._last = job
        try:
            with _translating_io_faults():
                return await asyncio.shield(job)
        except asyncio.CancelledError:
            job.add_done_callback(_retrieve_fault)
            raise

    async def close(
        self, handle: io.BufferedReader | _EndCheckedTar | _CappedTarGz
    ) -> None:
        if self._closed:
            return
        self._closed = True
        last = self._last
        if last is not None and not last.done():
            last.add_done_callback(lambda _job: _close_abandoned(handle))
        else:
            with _translating_io_faults():
                await _close_off_loop(handle)


async def _member_parts(
    member_file: Any, size: int, jobs: _HandleJobs
) -> AsyncIterator[bytes]:
    """Stream a snapshot's tar member of ``size`` bytes in part-sized chunks
    (bounded memory).

    Each read asks for at most what is left of the member: the
    member reader allocates the size it is asked for before it reads.
    ``jobs`` are its archive's, so the archive's close follows a cancelled read.
    """

    left = size
    while chunk := await jobs.run(member_file.read, min(_PART, left)):
        left -= len(chunk)
        yield chunk


async def _archive_file_member_streams(
    spool: Path, budget: _RestoreBudget, *, dropped: list[str] | None = None
) -> AsyncGenerator[tuple[str, AsyncIterator[bytes]], None]:
    """Single-pass streaming extraction of a backup archive's file members.

    Opens the spooled ``tar.gz`` ONCE, decompressed by ``GzipReader``, walks its
    members in order, judges each inline, and yields
    ``(name, chunk_stream)`` pairs for its file members, every chunk counted
    against ``budget``. The caller MUST fully consume each chunk stream before
    advancing to the next member (the walk reads sequentially).

    An archive whose bytes cannot be read back — truncated, or damaged gzip / tar
    framing — raises :class:`ArchiveUnreadableError`, from the
    member walk or from a member's chunk stream. So does one holding a member
    :func:`refuse_unrestorable_member` refuses — a link, special, absolute or
    ``..`` member, by the rule the fs extraction shares: it reads,
    but nothing can be restored from it, override or not. So does one that names
    one path both as a file and as a directory, which the store
    would hold as two keys or as the later one alone: the walk keeps every
    member's path it yields or passes as a directory (``MemberPaths``) and looks
    once it has passed the last, so its memory grows with the member count.

    The archive is read to its end, as the upload gate reads it:
    the walk goes through :class:`EndCheckedReader` and must stop at the
    end-of-archive marker, only zeros may follow it, each gzip member's header,
    CRC32 and ISIZE must check, only another gzip member or zero padding may
    follow one, and there may be at most 10,000 of them.
    ``GzipReader`` reads every gzip member, so a ``tar.gz`` of several restores
    whole.

    As at the upload gate, every byte the walk decompresses counts toward the
    budget's cap through a ``CappedReader``: headers,
    extended-header data, skipped data, padding and the zeros past the marker as
    well as member data. Past it is :class:`ArchiveTooLargeError`. The walk is
    held to the storage walks' header limits (``STORAGE_HEADER_LIMITS``): going
    past one, or a chain of extended headers too long for ``tarfile`` to read,
    is :class:`ArchiveUnreadableError`.

    With ``dropped``, a member landing at or under the reserved generation-marker
    root name is not yielded but its name appended; its data is read
    and counted all the same, so data that does not read is refused as any
    member's is. Every member is judged first, so only a file or
    directory at a relative, ``..``-free name reaches that decision.
    """

    with archive_read_errors_as_verdicts():
        archive = await _acquire_off_loop(
            _close_abandoned,
            lambda: _EndCheckedTar(
                GzipReader(open(spool, "rb")),
                max_bytes=budget.max_bytes,
                header_limits=STORAGE_HEADER_LIMITS,
            ),
        )
    jobs = _HandleJobs()
    paths = MemberPaths()
    try:
        while True:
            with archive_read_errors_as_verdicts():
                read = await jobs.run(archive.next_member)
            if read is None:
                break
            # Read without the tar root prefix, then judged before
            # the reserved decision, so an unrestorable member at the reserved
            # name is refused, not dropped.
            member = without_tar_root_prefix(read)
            if member is None:
                continue
            refuse_unrestorable_member(member)
            parts = None
            if member.isfile():
                member_file = archive.tar.extractfile(read)
                parts = budget.count(_fileobj_parts(member_file, read.size, jobs))
            if dropped is not None and is_reserved_root_member(member.name):
                dropped.append(member.name)
                if parts is not None:
                    async for _chunk in parts:
                        pass
                continue
            paths.add(member.name, is_dir=member.isdir())
            if parts is not None:
                yield member.name, parts
        # On the loop, which a thread would not spare: the sort holds the GIL.
        # Every off-loop job of this walk is spool I/O.
        if (collision := paths.collision()) is not None:
            path, below = collision
            raise ArchiveUnreadableError(
                f"archive holds a member that cannot be restored: {path!r} is "
                "named both as a file and as a directory"
                + ("" if below is None else f" (above {below!r})")
            )
        with archive_read_errors_as_verdicts():
            async for _zeros in archive.past_end_marker(jobs):
                pass
    finally:
        await jobs.close(archive)


async def _check_restorable_members(spool: Path, max_bytes: int) -> WorkingSetReport:
    """Walk the spooled ``tar.gz`` as restore does, and check its region files.

    The same member stream and decompressed-size budget as ``restore_backup``, so
    the health check refuses exactly what a restore would: an unsafe or unreadable
    member, an archive that does not read to its end (:class:`ArchiveUnreadableError`),
    or a bomb (:class:`ArchiveTooLargeError`). Each ``.mca`` member is read whole and
    checked by :func:`check_region_bytes`, as the restore gate checks each staged
    region; the other members' bytes are discarded.
    """

    budget = _RestoreBudget(max_bytes)
    # By name: a later member at a path restores over the earlier one.
    regions: dict[str, RegionFinding | None] = {}
    async with aclosing(
        _archive_file_member_streams(spool, budget, dropped=[])
    ) as members:
        async for name, parts in members:
            if not name.endswith(".mca"):
                async for _chunk in parts:
                    pass
                continue
            data = b"".join([part async for part in parts])
            regions[name] = check_region_bytes(name, data)
    return WorkingSetReport(
        scanned=len(regions),
        corrupt=[finding for finding in regions.values() if finding is not None],
    )


async def _fileobj_parts(
    member_file: Any, size: int, jobs: _HandleJobs
) -> AsyncIterator[bytes]:
    """Stream a tar member file object of ``size`` bytes in part-sized chunks
    (bounded memory).

    Each read asks for at most what is left of the member, as
    :func:`_member_parts` does. ``jobs`` are its archive's, so the
    archive's close follows a cancelled read.
    """

    left = size
    while True:
        with archive_read_errors_as_verdicts():
            chunk = await jobs.run(member_file.read, min(_PART, left))
        if not chunk:
            return
        left -= len(chunk)
        yield chunk


async def _put_file(client: S3Client, key: str, data: bytes | BinaryIO) -> None:
    """Write a file's ``data`` to ``key``: bytes in one PUT, a longer file in parts.

    The file is read once, from where it stands to its end, a part at a time and
    each read off the loop, so it is never all in memory. A file
    that ends within its first part goes out in one PUT too, as its bytes would:
    an extract writes thousands of small members, and a multipart upload costs
    three requests where a PUT costs one.
    """

    if isinstance(data, bytes):
        await client.put_object(key, data)
        return
    first = await asyncio.to_thread(data.read, _PART)
    second = await asyncio.to_thread(data.read, _PART) if first else b""
    if not second:
        await client.put_object(key, first)
        return
    read = [first, second]
    del first, second
    await client.upload_multipart(key, _parts_after(read, data))


async def _parts_after(read: list[bytes], data: BinaryIO) -> AsyncIterator[bytes]:
    """The parts already ``read``, each let go of as it is sent, then the rest of
    ``data``, a part at a time and each read off the loop."""

    while read:
        yield read.pop(0)
    while chunk := await asyncio.to_thread(data.read, _PART):
        yield chunk


async def _file_parts(spool: Path) -> AsyncIterator[bytes]:
    """Stream a local spool file in part-sized chunks (bounded memory)."""

    handle = await _acquire_off_loop(_close_abandoned, lambda: open(spool, "rb"))
    jobs = _HandleJobs()
    try:
        while True:
            chunk = await jobs.run(handle.read, _PART)
            if not chunk:
                return
            yield chunk
    finally:
        await jobs.close(handle)


async def _write_backup_targz(
    client: S3Client,
    snapshot_prefix: str,
    objs: list[S3Object],
    spool: Path,
    max_bytes: int | None = None,
    max_entries: int | None = None,
    on_member: Callable[[str], None] | None = None,
) -> None:
    """Write a self-contained ``tar.gz`` of the snapshot objects to ``spool``.

    Each body is written a chunk at a time as it arrives, so no more than a chunk
    of it is held in memory, however large the object.

    A legacy poisoned ``<snapshot>//.dir`` key (:func:`_is_poisoned_key_suffix`)
    is left out, as hydrate leaves it out: its member would be
    absolute, which the member rule refuses. So is a legacy
    non-canonical key, with a warning: the member rule refuses its name too.

    With ``max_bytes``, a tar longer than that is :class:`ArchiveTooLargeError`
    (``_CappedTarGz``), and with ``max_entries``, one of more members
    than that. ``on_member`` is called with each member's name before its
    object is read.
    """

    archive = await _run_spool_writer(
        spool, _CappedTarGz, spool, max_bytes, max_entries, reclaim=_close_abandoned
    )
    jobs = _HandleJobs()
    try:
        for name, obj in _named(objs, snapshot_prefix, "archive"):
            if _is_poisoned_key_suffix(name):
                continue
            if not is_canonical_name(name):
                _warn_non_canonical_key(obj.key, "archive")
                continue
            if on_member is not None:
                on_member(name)
            info = tarfile.TarInfo(name=name)
            info.size = obj.size
            left = obj.size
            # The header goes before the body is opened. Closing the body's
            # generator before its first read skips the ``finally`` that closes
            # the response, so a header refused or cancelled after the open
            # would leave the object's response open.
            await jobs.run(archive.tar.addheader, info)
            async with aclosing(await client.get_object(obj.key)) as body:
                async for chunk in body:
                    # Past the listed size is left out, as ``addfile`` leaves it.
                    if part := chunk[:left]:
                        await jobs.run(archive.tar.fileobj.write, part)
                        left -= len(part)
            if left:
                # What ``addfile`` raises on a body short of the listed size.
                raise OSError("unexpected end of data")
            await jobs.run(archive.tar.addpadding, info)
        # The end-of-archive marker, only once every member is in.
        await jobs.run(archive.tar.close)
    finally:
        await jobs.close(archive)


class _ObjectSearchView(SearchView):
    """A search's view of one leased snapshot, listed once, over one client."""

    def __init__(
        self,
        storage: ObjectStorage,
        client: S3Client,
        snapshot_prefix: str,
        tree: dict[str, dict[str, DirEntry]],
    ) -> None:
        self._storage = storage
        self._client = client
        self._snapshot_prefix = snapshot_prefix
        self._tree = tree

    async def list_dir(self, rel_path: RelPath) -> list[DirEntry]:
        entries = self._tree.get(self._storage._safe_subkey(rel_path))
        if entries is None:
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        # The tree is in memory: without this a walk over it never lets others run.
        await asyncio.sleep(0)
        return sorted(entries.values(), key=lambda e: e.name)

    async def read_file(self, rel_path: RelPath) -> bytes:
        sub = self._storage._safe_subkey(rel_path)
        return await _read_all(self._client, _key(self._snapshot_prefix, sub))


class _ObjectWorkingSetView(WorkingSetView):
    """Pinned read-only view of a working set for the object adapter.

    Acquires an active-reader lease on ``__aenter__``, capturing the snapshot prefix.
    All reads resolve against that pinned prefix; a concurrent publish cannot change
    what this view sees. ``__aexit__`` releases the lease.
    """

    def __init__(
        self,
        storage: ObjectStorage,
        community_id: CommunityId,
        server_id: ServerId,
    ) -> None:
        self._storage = storage
        self._community_id = community_id
        self._server_id = server_id
        self._snapshot_prefix: str | None = None
        self._leased = False

    async def __aenter__(self) -> WorkingSetView:
        try:
            async with shielded_exit(self._storage._client_factory()) as client:
                server_prefix = self._storage._server_prefix(
                    self._community_id, self._server_id
                )
                pointer = await self._storage._read_pointer(client, server_prefix)
                if pointer is None:
                    # Unpublished server — no snapshot to pin.
                    self._snapshot_prefix = None
                    return self
                self._snapshot_prefix = await self._storage._lease_live_snapshot(
                    client, self._community_id, self._server_id
                )
                self._leased = True
        except BaseException:
            # The client's exit runs after the lease is taken, and a task cancel
            # still reaches it through the shield. No ``__aexit__`` follows a failed
            # ``__aenter__``, so release the lease here.
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        if self._leased and self._snapshot_prefix is not None:
            self._storage._release_lease(self._snapshot_prefix)
            self._leased = False

    async def list_dir(self, rel_path: RelPath) -> list[DirEntry]:
        if self._snapshot_prefix is None:
            if not rel_path.parts:
                return []
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        sub = self._storage._safe_subkey(rel_path)
        dir_suffix = sub + "/" if sub else ""
        async with shielded_exit(self._storage._client_factory()) as client:
            objs = await client.list_level(_key(self._snapshot_prefix, dir_suffix))
        if not objs and sub:
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        return _entries_at_level(objs, self._snapshot_prefix, dir_suffix)

    async def pruned(self) -> bool:
        server_prefix = self._storage._server_prefix(
            self._community_id, self._server_id
        )
        async with shielded_exit(self._storage._client_factory()) as client:
            # Without the server lock, which the prune holds across its whole pack.
            # The pointer is read before the generation: the prune advances the
            # generation before it deletes the pointer.
            if await self._storage._read_pointer(client, server_prefix) is not None:
                return False
            return await self._storage._read_generation(client, server_prefix) > 0

    def open_file_stream(self, rel_path: RelPath) -> ByteStream:
        if self._snapshot_prefix is None:
            raise NotFoundError(f"file not found: {rel_path.value!r}")
        sub = self._storage._safe_subkey(rel_path)
        return self._stream_file(self._snapshot_prefix, sub, rel_path)

    async def _stream_file(
        self, prefix: str, sub: str, rel_path: RelPath
    ) -> AsyncIterator[bytes]:
        # The stream takes a lease of its own on its first iteration, as the fs
        # view's does: a stream left open past the view's exit would
        # otherwise read a prefix nothing leases. A stream opened
        # but never iterated holds none. ``prefix`` is bound when the stream is
        # opened, as fs binds its pinned path. The lease is a bare acquire, taken
        # while the view's lease still pins ``prefix``, so the first iteration has
        # to happen inside the view; after the view exits, the prefix may already
        # be reclaimed and the stream raise ``NotFoundError``. A stream already
        # started may outlive the view and keeps ``prefix`` leased until it
        # finishes or is closed. The lease is released after the body and the
        # client are closed, so nothing this stream opened outlives it.
        self._storage._acquire_lease(prefix)
        try:
            async with shielded_exit(self._storage._client_factory()) as client:
                key = _key(prefix, sub)
                if await client.head_object(key) is None:
                    raise NotFoundError(f"file not found: {rel_path.value!r}")
                async with aclosing(await client.get_object(key)) as body:
                    async for chunk in body:
                        yield chunk
        finally:
            self._storage._release_lease(prefix)
