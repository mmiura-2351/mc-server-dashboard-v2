"""Storage-backed adapter for the servers :class:`BackupArchiveStore` seam.

Binds the servers backup seam to the real :class:`Storage` Port (its
``BackupStore`` slice, STORAGE.md Section 3.3). An adapter-layer composition across
bounded contexts (mirroring ``StorageFileStoreAdapter``); the servers *domain* and
*application* never construct a storage adapter — the wiring does.

The seam translates the storage value objects (``BackupKey`` wraps the opaque
archive ref) and the storage errors so no storage type crosses back into the
servers layer: ``NotFoundError`` -> :class:`BackupNotFoundError`,
``IntegrityCheckError`` -> :class:`BackupCorruptError`,
``StorageUnavailableError`` -> :class:`BackupStorageUnavailableError` (#2270),
and ``ArchiveUnreadableError`` -> :class:`BackupUnreadableError` (#2371), as is
``ArchiveTooLargeError`` (#3237): an archive past the decompressed-size cap can
never be restored either, override or not. At create, ``ArchiveTooLargeError``
-> :class:`BackupTooLargeError` instead (#3859): the working set is too large to
archive, past the decompressed-size cap or the backup entry cap (#3932), and
nothing was written.

The ``StorageUnavailableError`` translation covers every method that reaches the
store, so one outage yields one storage type at the seam and one status at the edge
(503 ``storage_unavailable``, issue #2378). :meth:`open` included: the download
route now begins the stream before it writes the headers (issue #2415), so the
locating half of the read can still choose that status. Only an outage that strikes
once the body is already flowing has no status left to choose, and stays the
truncated body guarded by the route's byte count (#2318).

Both storage backends produce that typed error, so the same physical fault yields the
identical wire response whichever backend is wired: the object client translates a
backend 5xx / transport failure into ``ObjectStoreUnavailableError`` on the read
operations too, not just the writes (issues #2376, #2378), and the ``FsStorage``
backend — the M1 default — translates a transient I/O errno into
``StorageUnavailableError`` at its own backup boundary (issue #2555). Catching the
shared :class:`StorageUnavailableError` base here is what makes the two paths
converge on one status.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

from mc_server_dashboard_api.archive_member import MAX_SERVER_PROPERTIES_BYTES
from mc_server_dashboard_api.http_streaming import aclose_stream
from mc_server_dashboard_api.servers.domain.backup_store import (
    BackupArchiveStore,
    KeptArchive,
    SnapshotScan,
    StoredArchive,
    StoredServer,
)
from mc_server_dashboard_api.servers.domain.errors import (
    BackupCorruptError,
    BackupNotFoundError,
    BackupRestorePartiallyPublishedError,
    BackupRestorePublicationUnknownError,
    BackupStorageUnavailableError,
    BackupTooLargeError,
    BackupUnreadableError,
)
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)
from mc_server_dashboard_api.storage.domain.errors import (
    ArchivePropertiesTooLargeError,
    ArchiveTooLargeError,
    ArchiveUnreadableError,
    IntegrityCheckError,
    NotFoundError,
    RestorePartiallyPublishedError,
    RestorePublicationUnknownError,
    StorageUnavailableError,
)
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)

# What a restore's answer says of a backup whose root server.properties is past
# the cap (issue #5065), as BackupUnreadableError.refusal.
_PROPERTIES_TOO_LARGE = (
    "The backup's server.properties is larger than "
    f"{MAX_SERVER_PROPERTIES_BYTES >> 20} MiB ({MAX_SERVER_PROPERTIES_BYTES} "
    "bytes), the largest a server can start with."
)


def _scope(
    community_id: CommunityId, server_id: ServerId
) -> tuple[StorageCommunityId, StorageServerId]:
    return (
        StorageCommunityId(community_id.value),
        StorageServerId(server_id.value),
    )


class StorageBackupStoreAdapter(BackupArchiveStore):
    """Bind the servers backup seam to the Storage backup slice."""

    def __init__(self, *, storage: Storage) -> None:
        self._storage = storage

    async def current_generation(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> int:
        community, server = _scope(community_id, server_id)
        try:
            return await self._storage.settled_generation(community, server)
        except StorageUnavailableError as exc:
            raise BackupStorageUnavailableError(str(server_id.value)) from exc

    async def create_from_current(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.create_backup_from_current(
                community, server, key=BackupKey(storage_ref)
            )
        except NotFoundError as exc:
            raise BackupNotFoundError(str(server_id.value)) from exc
        except IntegrityCheckError as exc:
            # The working set is structurally corrupt: refuse to archive it (#739).
            # Translate to the servers error so no storage type crosses the seam,
            # carrying the corrupt-file count for the edge log/audit.
            raise BackupCorruptError(
                str(server_id.value), corrupt_count=len(exc.report.corrupt)
            ) from exc
        except ArchiveTooLargeError as exc:
            # The working set's archive would be past the decompressed-size cap
            # restore and the upload gate hold it to (#3859), or the upload gate's
            # entry cap (#3932): none was written.
            raise BackupTooLargeError(str(server_id.value)) from exc
        except StorageUnavailableError as exc:
            # The object store surfaced a transport/backend failure during the archive
            # upload (issue #2270): a botocore ClientError (e.g. the SeaweedFS 500
            # InternalError on UploadPart) or a connection/timeout, already translated
            # to a storage type at the object-client boundary. Translate again here so
            # no storage type crosses the seam back into the servers layer.
            raise BackupStorageUnavailableError(str(server_id.value)) from exc

    async def list_archive_refs(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[str]:
        community, server = _scope(community_id, server_id)
        try:
            keys = await self._storage.list_backups(community, server)
        except StorageUnavailableError as exc:
            # The delete-server reclaim enumerates archive refs between the pack and
            # the row delete (issue #2378). Without this the same outage that makes
            # the pack raise the typed error leaks a raw storage type here, so one
            # DELETE would surface as 503 or 500 depending on which call lost.
            raise BackupStorageUnavailableError(str(server_id.value)) from exc
        return [k.value for k in keys]

    async def list_archives(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[StoredArchive]:
        community, server = _scope(community_id, server_id)
        try:
            entries = await self._storage.list_backup_entries(community, server)
        except StorageUnavailableError as exc:
            # As list_archive_refs: the reclaim reads the typed error (#4106).
            raise BackupStorageUnavailableError(str(server_id.value)) from exc
        return [
            StoredArchive(storage_ref=e.key.value, modified_at=e.modified_at)
            for e in entries
        ]

    async def record_kept_archive(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        storage_ref: str | None,
    ) -> None:
        community, server = _scope(community_id, server_id)
        key = None if storage_ref is None else BackupKey(storage_ref)
        try:
            await self._storage.record_kept_backup(community, server, key)
        except StorageUnavailableError as exc:
            # As the archive deletes DeleteServer makes beside it (issue #4165).
            raise BackupStorageUnavailableError(str(server_id.value)) from exc

    async def list_stored_servers(self) -> list[StoredServer]:
        try:
            stored = await self._storage.list_stored_servers()
        except StorageUnavailableError as exc:
            # As list_archives: the reclaim reads the typed error (#4165).
            raise BackupStorageUnavailableError("the stored servers") from exc
        return [
            StoredServer(
                community_id=CommunityId(s.community_id.value),
                server_id=ServerId(s.server_id.value),
                kept=(
                    None
                    if s.kept is None
                    else KeptArchive(
                        storage_ref=None if s.kept.key is None else s.kept.key.value
                    )
                ),
            )
            for s in stored
        ]

    async def restore(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        storage_ref: str,
        force: bool = False,
        fence: Callable[[], Awaitable[None]] | None = None,
        check_properties: Callable[[bytes | None], Awaitable[None]] | None = None,
    ) -> int:
        community, server = _scope(community_id, server_id)
        try:
            report = await self._storage.restore_backup(
                community,
                server,
                BackupKey(storage_ref),
                force=force,
                fence=fence,
                check_properties=check_properties,
            )
        except NotFoundError as exc:
            raise BackupNotFoundError(storage_ref) from exc
        except IntegrityCheckError as exc:
            # The extracted backup is structurally corrupt and ``force`` was not
            # set: Storage refused to publish it (#743). Translate to the servers
            # error so no storage type crosses the seam, carrying the corrupt count
            # for the edge log/audit; ``current`` is untouched.
            raise BackupCorruptError(
                storage_ref, corrupt_count=len(exc.report.corrupt)
            ) from exc
        except (ArchiveUnreadableError, ArchiveTooLargeError) as exc:
            # The archive's bytes could not be read back while extracting it (issue
            # #3230): truncated, or damaged gzip / tar framing — or they hold
            # nothing a restore can stage, an unsafe member or a bomb past the
            # decompressed-size cap (issue #3237). The same verdict the sweep's
            # probe reaches, so it crosses the seam as the same error. Of those
            # causes only a root server.properties past 4 MiB is named to the
            # user (issue #5065): the platform's own backup can hold one.
            raise BackupUnreadableError(
                storage_ref,
                why=str(exc),
                refusal=(
                    _PROPERTIES_TOO_LARGE
                    if isinstance(exc, ArchivePropertiesTooLargeError)
                    else None
                ),
            ) from exc
        except (
            RestorePartiallyPublishedError,
            RestorePublicationUnknownError,
        ) as exc:
            # The backup is live, or may be: the store's restore failed after the
            # flip, or its flip could not be confirmed (issue #3564). Carry the
            # corrupt count, and the cause translated like any other restore
            # failure.
            cause: Exception = exc.cause
            if isinstance(cause, StorageUnavailableError):
                cause = BackupStorageUnavailableError(str(server_id.value))
                cause.__cause__ = exc.cause
            published = (
                BackupRestorePublicationUnknownError
                if isinstance(exc, RestorePublicationUnknownError)
                else BackupRestorePartiallyPublishedError
            )
            raise published(
                storage_ref, cause=cause, corrupt_count=len(exc.report.corrupt)
            ) from exc
        except StorageUnavailableError as exc:
            # The object store surfaced a transport/backend failure during the restore
            # (issue #2273): already translated to a storage type at the object-client
            # boundary. Translate again here so no storage type crosses the seam back
            # into the servers layer, mirroring create_from_current.
            raise BackupStorageUnavailableError(str(server_id.value)) from exc
        # A forced restore can publish a corrupt working set; return the corrupt
        # region count (0 when healthy) so the use case can quarantine + audit the
        # forced corrupt restore (#743).
        return len(report.corrupt)

    async def check_backup_health(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        community, server = _scope(community_id, server_id)
        try:
            report = await self._storage.check_backup_health(
                community, server, BackupKey(storage_ref)
            )
        except NotFoundError as exc:
            raise BackupNotFoundError(storage_ref) from exc
        except (ArchiveUnreadableError, ArchiveTooLargeError) as exc:
            # The object backend's readability probe could not stream the stored
            # archive back in full (issue #2371) — a verdict about the archive's
            # BYTES, which has no ``WorkingSetReport`` to report a corrupt count
            # from. Translate to its own servers error so the sweep can quarantine
            # it and say why, without a storage type crossing the seam. An archive
            # past the decompressed-size cap is the same verdict (issue #3237): no
            # restore can extract it, so the sweep records it and moves on.
            raise BackupUnreadableError(storage_ref, why=str(exc)) from exc
        except StorageUnavailableError as exc:
            # The probe reads every archive byte, so a backend outage lands here
            # readily (issue #2371). It is NOT a verdict about the archive: keeping
            # it a distinct servers error is what stops the sweep from quarantining
            # every backup in the deployment over one bad minute.
            raise BackupStorageUnavailableError(storage_ref) from exc
        return len(report.corrupt)

    async def check_current_health(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> int | SnapshotScan:
        community, server = _scope(community_id, server_id)
        try:
            report = await self._storage.check_current_health(community, server)
        except NotFoundError:
            # No published snapshot for this server: nothing to fsck. The sweep
            # treats this as "skip" rather than an error (a server may be created
            # but never started/published).
            return SnapshotScan.NOT_PUBLISHED
        if report is None:
            # The backend walked nothing (issue #2377): it has no local working set
            # to examine (the #926 limitation), so there is no corrupt count to
            # report — not a count of zero, which the sweep would read as a real
            # clean verdict.
            return SnapshotScan.NOT_EXAMINED
        return len(report.corrupt)

    async def delete(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> None:
        community, server = _scope(community_id, server_id)
        # delete_backup is idempotent (STORAGE.md Section 3.3): a missing archive
        # is a no-op, so no NotFoundError translation is needed here.
        try:
            await self._storage.delete_backup(community, server, BackupKey(storage_ref))
        except StorageUnavailableError as exc:
            # A store outage is not the idempotent missing-archive case: the archive
            # may still be there. Translate at the seam (issue #2378) so the edge
            # reports the same transient 503 it reports for every other backup write.
            raise BackupStorageUnavailableError(str(server_id.value)) from exc

    async def prune_to_final_snapshot(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        community, server = _scope(community_id, server_id)
        # The DeleteServer reclaim path (issue #777): Storage packs ``current/`` into
        # a retained final tar.gz and drops the working-set tree, fail-closed on a
        # pack failure. No NotFoundError translation: an unpublished snapshot is a
        # no-op on Storage, not an error.
        try:
            await self._storage.prune_to_final_snapshot(community, server, fence=fence)
        except StorageUnavailableError as exc:
            # The pack drives object-store writes (upload_multipart / delete_object): a
            # transport/backend failure surfaces as a storage type (issue #2273).
            # Translate at the seam so no storage type crosses back into the servers
            # layer, mirroring create_from_current.
            raise BackupStorageUnavailableError(str(server_id.value)) from exc

    def open(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        storage_ref: str,
        byte_range: tuple[int, int] | None = None,
    ) -> AsyncIterator[bytes]:
        community, server = _scope(community_id, server_id)
        # open_backup raises NotFoundError on the stream's first iteration — both
        # backends locate the archive as they open it (issue #2341) — so the
        # translation into the servers error wraps the iteration, not the call.
        return self._open(community, server, BackupKey(storage_ref), byte_range)

    async def _open(
        self,
        community: StorageCommunityId,
        server: StorageServerId,
        key: BackupKey,
        byte_range: tuple[int, int] | None,
    ) -> AsyncIterator[bytes]:
        # ``async for`` does not forward a close to the stream it drives, so the
        # Storage stream, and the client or descriptor it holds, is closed here
        # on every way out, a close of this one included (issue #3318).
        stream: AsyncIterator[bytes] | None = None
        try:
            stream = self._storage.open_backup(
                community, server, key, byte_range=byte_range
            )
            async for chunk in stream:
                yield chunk
        except NotFoundError as exc:
            raise BackupNotFoundError(key.value) from exc
        except StorageUnavailableError as exc:
            # A store outage on the locating half of the read reaches the route
            # before any byte is on the wire (issue #2415), so it must arrive as
            # the servers type the route answers 503 for rather than as a storage
            # type crossing the seam. An outage that strikes mid-body translates
            # the same way and still aborts the response — the status is committed
            # by then (issue #2318).
            raise BackupStorageUnavailableError(str(server.value)) from exc
        finally:
            if stream is not None:
                await aclose_stream(stream)

    async def store(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        stream: AsyncIterator[bytes],
        storage_ref: str,
    ) -> None:
        community, server = _scope(community_id, server_id)
        try:
            await self._storage.put_backup(
                community, server, stream, key=BackupKey(storage_ref)
            )
        except StorageUnavailableError as exc:
            # put_backup drives an object-store upload_multipart: a transport/backend
            # failure surfaces as a storage type (issue #2273). Translate at the seam
            # so no storage type crosses back into the servers layer, mirroring
            # create_from_current.
            raise BackupStorageUnavailableError(str(server_id.value)) from exc

    async def size(
        self, *, community_id: CommunityId, server_id: ServerId, storage_ref: str
    ) -> int:
        community, server = _scope(community_id, server_id)
        try:
            return await self._storage.backup_size(
                community, server, BackupKey(storage_ref)
            )
        except NotFoundError as exc:
            raise BackupNotFoundError(storage_ref) from exc
        except StorageUnavailableError as exc:
            # The size probe backs the download route's declared Content-Length and
            # runs before any byte is on the wire (issue #2378), so translating here
            # is what lets that route answer 503 instead of a generic 500.
            raise BackupStorageUnavailableError(str(server_id.value)) from exc
