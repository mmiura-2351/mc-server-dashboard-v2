"""Backup-management use cases with state branching (REQUIREMENTS.md Section 6.9, 6.11).

These run after the route's authorization dependency admitted the caller, so they assume
an authorized member and only do the backup work. Create branches on server state per
the Section 6.9 table:

- **at rest** (``server.is_at_rest()``: desired=stopped, observed in {stopped, unknown,
  crashed}) -> archive directly from the authoritative Storage copy, through the
  :class:`BackupArchiveStore` seam (FR-BAK-2). The server must also be released
  (``server.is_quiescent()``): while a stop still holds its Worker, ``current`` lacks
  the final snapshot in flight, so the create is refused 409 ``server_assigned``.
  Restore is refused the same way, since that snapshot would publish over it.
- **running** (desired=running, observed=running, a worker assigned) -> on-demand
  snapshot (the :class:`SnapshotServer` hook) whose worker path quiesces safely
  (save-off + non-blocking save-all + settle-wait), so the live working set is published
  to the authoritative copy, then archive that fresh snapshot. The archive always reads
  the authoritative copy; the running path only makes that copy current first (Section
  6.9, FR-BAK-2).
- **anything else** (starting/stopping/restarting/crashed, or a desired/observed
  mismatch) -> :class:`BackupUnsettledError` (409): neither source is well-defined.

Each create writes the archive **before** it records its :class:`Backup` metadata row
(source manual or scheduled, the archive ref, its size, the actor), and an upload stores
its archive the same way. The row is inserted with its size in one transaction, so no
row is recorded ahead of its archive. A failure after the archive write and before the
row's COMMIT is sent, a cancellation included, deletes the archive again (best effort).
After a cancellation the delete is shielded from a later one and bounded, so an API
shutdown that cancels the backup waits for it at most 5 s; after any other failure it is
awaited unshielded and with no bound. A cancellation during the archive write has
nothing to delete yet. Once the COMMIT is sent, its outcome is unknown, since a COMMIT
can apply and still raise: the archive is kept and a WARNING logged. A crash, a delete
that fails or that a cancellation stopped, or an unconfirmed COMMIT that did not apply
leaves an archive with no row: no listing shows it, and the row-less archive reclaim
deletes it after its grace (``rowless_archive_gc``).

Restore requires the server **at rest** (FR-BAK-4): a hot replacement of a live
working set is unsafe, so a running server is 409. Restore republishes the
archive into the authoritative copy atomically; the restored state hydrates on the
next start with no extra work (hydrate reads ``current``).

Delete removes both the archive and the metadata row. Ordering: the **archive is deleted
first, the metadata row last** — so a crash between the two leaves a metadata row whose
archive is already gone (a dangling-pointer row), never a metadata row deleted while its
archive lingers as an unreferenced orphan with no row to find it by. The dangling row is
fixable, not harmless: delete is idempotent and re-running it removes the row, but until
then it is listed as a backup that cannot be downloaded or restored, and retention ranks
it by its health like a row with an archive while its size is recorded (only a NULL size
ranks behind), so a scheduled one can keep a slot a real backup needed.
``delete_backup`` on Storage is idempotent, so the archive delete is safe to retry.

The dangling-row repair (:class:`DeleteDanglingBackups`) does not follow this order. It
deletes the row of a backup whose archive the store reports missing and sends the store
no archive delete, so a NotFound that was false does delete a row while its archive
lingers. The row-less archive reclaim deletes that archive once the grace has passed
since a pass first saw it with no row.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import tarfile
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
)
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import IO, BinaryIO

from mc_server_dashboard_api.archive_member import (
    MAX_SERVER_PROPERTIES_BYTES,
    STORAGE_HEADER_LIMITS,
    CapExceededError,
    CappedReader,
    EndCheckedReader,
    GzipMemberLimitError,
    GzipReader,
    HeaderCheckedTarInfo,
    HeaderLimitError,
    MemberPaths,
    unrestorable_reason,
    without_tar_root_prefix,
)
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.operations import (
    BACKUP_DELETE,
    BACKUP_DELETE_DANGLING,
    TARGET_BACKUP,
)
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.member_name import member_name_refusal
from mc_server_dashboard_api.servers.application.archive_validation import (
    run_archive_validation,
)
from mc_server_dashboard_api.servers.application.files import (
    _TAR_GZ_READ_ERRORS,
    MAX_DECOMPRESSED_BYTES,
    _refuse_dir_at_root_properties,
    _refuse_reserved_root_name,
)
from mc_server_dashboard_api.servers.application.load_server import load_server
from mc_server_dashboard_api.servers.application.log_cause import log_cause
from mc_server_dashboard_api.servers.application.manage_server import (
    config_after_restore,
)
from mc_server_dashboard_api.servers.application.platform_properties import (
    assigned_resource_pack,
    read_properties,
)
from mc_server_dashboard_api.servers.application.plugin_cache import (
    holds_blob,
    holds_intact_blob,
    ingest_into_cache,
)
from mc_server_dashboard_api.servers.application.plugin_facts import (
    PluginFactsRefresh,
)
from mc_server_dashboard_api.servers.application.plugin_manifest import (
    parse_manifest_at_ingest,
)
from mc_server_dashboard_api.servers.application.plugins import (
    allocate_bedrock_port_if_geyser,
    release_bedrock_port_if_no_geyser,
    settle_owed_changes,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    SnapshotServer,
)
from mc_server_dashboard_api.servers.application.spooled_upload import (
    read_off_loop,
    size_of,
)
from mc_server_dashboard_api.servers.domain.author_directory import (
    AuthorDirectory,
)
from mc_server_dashboard_api.servers.domain.backup import (
    Backup,
    BackupHealth,
    BackupId,
    BackupSource,
    BackupStatistics,
)
from mc_server_dashboard_api.servers.domain.backup_retention import (
    RetentionPolicy,
    backups_to_prune,
)
from mc_server_dashboard_api.servers.domain.backup_store import BackupArchiveStore
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.display_name import fitted_display_name
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupCorruptError,
    BackupNotFoundError,
    BackupRestoreIncompleteError,
    BackupRestorePartiallyPublishedError,
    BackupRestorePublicationUnknownError,
    BackupStorageLowError,
    BackupStorageUnavailableError,
    BackupUnchangedError,
    BackupUnreadableError,
    BackupUnsettledError,
    FileTooLargeError,
    InvalidBackupArchiveError,
    InvalidFilePathError,
    InvalidRetentionPolicyError,
    LifecycleLockLostError,
    PluginCacheStorageUnavailableError,
    PluginReconcileIncompleteError,
    RestoredPropertiesTooLargeError,
    RetentionAlreadySetError,
    ServerBusyError,
    ServerFileNotFoundError,
    ServerFileStorageUnavailableError,
    ServerNotStoppedError,
    StoreNotOwnedError,
    UnsupportedPluginServerTypeError,
    WorkingSetSeedFailedError,
)
from mc_server_dashboard_api.servers.domain.file_store import FileEntryKind, FileStore
from mc_server_dashboard_api.servers.domain.groups import GroupKind
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.plugin import (
    MAX_PLUGIN_FILENAME_BYTES,
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
    content_dir_for_server_type,
    is_valid_plugin_filename,
    loader_type_for_server_type,
    modrinth_loader_for_server_type,
    sanitize_plugin_filename,
    strip_disabled_suffix,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import PluginCacheStore
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.server_properties import (
    ResourcePackProperties,
    apply_platform_properties,
    new_rcon_password,
    platform_properties_fit,
)
from mc_server_dashboard_api.servers.domain.store_capacity import (
    CapacityLevel,
    StoreCapacity,
)
from mc_server_dashboard_api.servers.domain.store_ownership import StoreOwnership
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
)

_LOG = logging.getLogger(__name__)

# How much of an uploaded archive's member is drained at a time: one bounded
# block in flight, never the whole member.
_UPLOAD_STREAM_CHUNK = 1024 * 1024

# The working-set path of the file whose platform-managed keys a restore re-applies.
_PROPERTIES_REL_PATH = "server.properties"

# What a restore's answer says of a backup whose root server.properties the platform
# keys would take past 4 MiB, as the restore and the server's next start write them, as
# RestoredPropertiesTooLargeError.refusal.
_PROPERTIES_PAST_THE_CAP = (
    "The backup's server.properties would be larger than "
    f"{MAX_SERVER_PROPERTIES_BYTES >> 20} MiB ({MAX_SERVER_PROPERTIES_BYTES} "
    "bytes), the largest a server can start with, once this server's port, "
    "RCON and resource pack settings are written to it, as the restore and "
    "the server's next start write them."
)

# How many characters of an uploaded member name a refusal echoes: a PAX long name
# compresses to almost nothing, so an unbounded echo would amplify a tiny upload into a
# huge 422 body.
_MAX_ECHOED_NAME_CHARS = 256

# The most members an uploaded backup may hold, files and directories. Both backup
# writers write no backup of more, so a backup the platform writes uploads again: a
# working set of more is refused at create, 409 ``working_set_too_large``. It is far
# above the files upload's 10,000, since a backup holds a member for every file of the
# working set, a map plugin's tiles included. The gate was measured to walk a member in
# about 40 to 70 us, so a million take about a minute; with no cap, 8 GiB of 512-byte
# headers would be 16 Mi members. Restore has no entry cap, so this bounds how many
# files an uploaded backup restores.
MAX_BACKUP_ENTRIES = 1_000_000

# The most an uploaded backup may hold compressed: what the backup writers can write.
# They hold a backup's tar to ``MAX_DECOMPRESSED_BYTES``, and gzip writes a tar of
# incompressible data, as world region files are, 0.0305% longer than it is: 5 bytes a
# 16 KiB stored block, and 2.5 MiB at 8 GiB. So the cap allows a 1,024th more, 8 MiB,
# and a backup the platform wrote uploads again.
MAX_BACKUP_UPLOAD_BYTES = MAX_DECOMPRESSED_BYTES + MAX_DECOMPRESSED_BYTES // 1024

# How long a backup cancelled before its row's COMMIT spends deleting its archive. A
# store that does not answer holds the backup, and an API shutdown that cancelled it, no
# longer than this, which keeps the cleanup inside Docker's 10 s stop default for the
# api service. Only a cancellation is bounded: after any other failure the delete is
# awaited as it is.
_DISCARD_TIMEOUT_SECONDS = 5.0

# Archive deletes still running after their cancelled backup stopped waiting: the strong
# reference keeps a delete alive to its end once a later cancellation has stopped the
# wait.
_DISCARDS: set[asyncio.Task[None]] = set()

# The health of a backup a check found it cannot stand in for its generation: its
# archive could not be read back, or its world is corrupt.
_UNSOUND_HEALTH = frozenset({BackupHealth.UNREADABLE, BackupHealth.QUARANTINED})


def _is_running(server: Server) -> bool:
    return (
        server.desired_state is DesiredState.RUNNING
        and server.observed_state is ObservedState.RUNNING
        and server.assigned_worker_id is not None
    )


@dataclass(frozen=True)
class CreateBackup:
    """Create a backup, branching at-rest -> Storage / running -> snapshot.

    ``backup:create`` (manual) and the scheduled path both run through here; the
    ``source`` and ``created_by`` differ per caller.

    A scheduled create records the store generation it read before its archive, and of a
    server at rest it writes nothing when the newest scheduled backup not found
    unreadable or quarantined since already holds that generation: it raises
    :class:`BackupUnchangedError` instead. Past that check, it writes nothing either
    while the store's capacity is ``low``: it raises :class:`BackupStorageLowError`. At
    ``unknown`` it writes its archive. Neither check applies to any other source.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    snapshot_server: SnapshotServer
    clock: Clock
    store_capacity: StoreCapacity
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        source: BackupSource,
        created_by: uuid.UUID | None = None,
    ) -> Backup:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the at-rest check, the (possibly
        # running-path snapshot) source preparation, and the archive of ``current``: a
        # lock-holding restore that republishes ``current`` mid-tar would otherwise tear
        # the archive.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)

            running = _is_running(server)
            if running:
                await self.snapshot_server(
                    community_id=server.community_id, server_id=server.id
                )
            elif not server.is_quiescent():
                # starting / stopping / restarting / crashed / mismatch: no source. At
                # rest but still held for the final snapshot: ``current`` lacks that
                # snapshot, so archiving it now would miss it.
                raise server.not_quiescent_error(BackupUnsettledError)

            generation: int | None = None
            if source is BackupSource.SCHEDULED:
                # Read before the archive, so the archive holds at least this generation
                # and a later skip never misses a change.
                generation = await self.backup_store.current_generation(
                    community_id=community_id, server_id=server_id
                )
                # Only at rest: a running world changes without the generation
                # moving until a snapshot publishes it.
                if not running and await self._unchanged(server_id, generation):
                    raise BackupUnchangedError(str(server_id.value))
                # After the unchanged check, so an idle world keeps reporting
                # ``unchanged``; only a backup that would write is refused.
                if self.store_capacity.status().level is CapacityLevel.LOW:
                    raise BackupStorageLowError(str(server_id.value))

            # Write the archive BEFORE recording its row, so no row is recorded ahead of
            # its archive. A failure after the write and before the row's COMMIT is sent
            # deletes the archive again (best effort, :func:`_discard_archive`); after
            # it, the archive is kept.
            storage_ref = uuid.uuid4().hex
            created_at = self.clock.now()
            # The lock may have been lost during the snapshot.
            await lock.ensure_held()
            # Both the at-rest path and the running path (after the snapshot just
            # published) archive the authoritative copy (FR-BAK-2).
            await self.backup_store.create_from_current(
                community_id=community_id,
                server_id=server_id,
                storage_ref=storage_ref,
            )
            commit_sent = False
            try:
                backup = Backup(
                    id=BackupId.new(),
                    server_id=server_id,
                    storage_ref=storage_ref,
                    size_bytes=await self.backup_store.size(
                        community_id=community_id,
                        server_id=server_id,
                        storage_ref=storage_ref,
                    ),
                    source=source,
                    # Healthy by construction: ``create_from_current`` runs through the
                    # integrity gate, which refuses to archive a corrupt working set.
                    health=BackupHealth.HEALTHY,
                    created_by=created_by,
                    created_at=created_at,
                    generation=generation,
                )
                # The archive write can take minutes; check again before the row.
                await lock.ensure_held()
                async with self.uow:
                    # The savepoint sends the INSERT, so a refused one raises
                    # here, before the COMMIT is sent.
                    async with self.uow.savepoint():
                        await self.uow.backups.add(backup)
                    commit_sent = True
                    await self.uow.commit()
            except BaseException as exc:
                if commit_sent:
                    _keep_unconfirmed_archive(backup)
                else:
                    await _discard_archive(
                        self.backup_store,
                        community_id=community_id,
                        server_id=server_id,
                        storage_ref=storage_ref,
                        cancelled=isinstance(exc, asyncio.CancelledError),
                    )
                raise
            return backup

    async def _unchanged(self, server_id: ServerId, generation: int) -> bool:
        """Whether the newest sound scheduled backup was taken at ``generation``.

        A row found unreadable or quarantined since it was written holds no
        restorable copy of that generation, so it does not count.
        """

        async with self.uow:
            rows = await self.uow.backups.list_for_server(server_id)
        previous = next(
            (
                b
                for b in rows
                if b.source is BackupSource.SCHEDULED
                and b.health not in _UNSOUND_HEALTH
            ),
            None,
        )
        return previous is not None and previous.generation == generation


async def _discard_archive(
    backup_store: BackupArchiveStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    storage_ref: str,
    cancelled: bool,
) -> None:
    """Delete an archive whose row was not recorded.

    Only for a failure before the row's COMMIT is sent: after it the row may stand, and
    :func:`_keep_unconfirmed_archive` keeps the archive. Best effort: a delete that
    fails is logged and the caller's own failure is raised. The archive left behind has
    no row, so no listing shows it, and the row-less archive reclaim deletes it after
    its grace. It runs without a lifecycle-lock check: the ref is new, so nothing else
    can be using the archive.

    When the failure is a cancellation (``cancelled``), such as an API shutdown's, the
    delete runs as its own task, shielded: a later cancellation stops only the wait, and
    the delete goes on. It is bounded by :data:`_DISCARD_TIMEOUT_SECONDS`, and one that
    runs out is logged like a delete that failed. After any other failure the delete is
    awaited as it is, with no bound, so a slow store only delays the failure's answer.
    """

    delete = _delete_unrecorded_archive(
        backup_store,
        community_id=community_id,
        server_id=server_id,
        storage_ref=storage_ref,
        timeout=_DISCARD_TIMEOUT_SECONDS if cancelled else None,
    )
    if not cancelled:
        await delete
        return
    discard = asyncio.create_task(delete)
    _DISCARDS.add(discard)
    discard.add_done_callback(_DISCARDS.discard)
    await asyncio.shield(discard)


async def _delete_unrecorded_archive(
    backup_store: BackupArchiveStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    storage_ref: str,
    timeout: float | None,
) -> None:
    try:
        async with asyncio.timeout(timeout):
            await backup_store.delete(
                community_id=community_id,
                server_id=server_id,
                storage_ref=storage_ref,
            )
    except Exception:  # a delete that ran out of time included
        _LOG.warning(
            "could not delete the archive of a backup whose row was not recorded",
            exc_info=True,
            extra={"server_id": str(server_id.value), "storage_ref": storage_ref},
        )


def _keep_unconfirmed_archive(backup: Backup) -> None:
    """Keep the archive of a row whose COMMIT was sent but not confirmed.

    A COMMIT can apply and still raise: its answer lost with the connection, a
    cancellation while awaiting it, or a failure leaving the block after it. The row may
    stand, and deleting its archive would leave it dangling. So the archive is kept and
    logged. If the COMMIT did not apply, the archive has no row, so no listing shows it,
    and the row-less archive reclaim deletes it after its grace.
    """

    _LOG.warning(
        "kept the archive of a backup whose row commit was not confirmed",
        extra={
            "server_id": str(backup.server_id.value),
            "storage_ref": backup.storage_ref,
            "backup_id": str(backup.id.value),
        },
    )


class _NullAuthorDirectory(AuthorDirectory):
    """A directory that resolves no names (the default when none is wired)."""

    async def usernames_for(self, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        return {}


@dataclass(frozen=True)
class ListedBackup:
    """A backup with its author's display username resolved.

    ``created_by_username`` is resolved through the :class:`AuthorDirectory`
    seam. It is ``None`` when the backup has no actor (a scheduled backup) or when
    the author id no longer resolves (a deleted user) — the client then falls back
    to showing the raw id.
    """

    backup: Backup
    created_by_username: str | None


@dataclass(frozen=True)
class ListBackups:
    """List a server's backups newest-first (backup:read).

    Community-scoped: a backup whose server is outside the path community is never
    returned (no cross-community signal, FR-COMM-3).

    Resolves each backup's ``created_by`` to a display username through the
    :class:`AuthorDirectory` seam, in a single batch lookup over the page's distinct
    author ids — never one lookup per row.

    Lazily backfills legacy NULL ``size_bytes`` rows on read: when such a row is listed
    and its archive still exists, the size is computed via the archive store and
    persisted, so it is a one-time per-row cost and the WebUI's total is a full sum.

    That probe makes this a storage-touching route: a store fault fails the listing
    rather than degrading it to null sizes. The decision, and which faults reach the
    edge as 503 rather than 500, are in :func:`_backfill_null_sizes`.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    users: AuthorDirectory = _NullAuthorDirectory()

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[ListedBackup]:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
            rows = await self.uow.backups.list_for_server(server_id)
        rows = await _backfill_null_sizes(
            self.uow, self.backup_store, community_id, server_id, rows
        )
        author_ids = {row.created_by for row in rows if row.created_by is not None}
        usernames = await self.users.usernames_for(list(author_ids))
        return [
            ListedBackup(
                backup=row,
                created_by_username=(
                    usernames.get(row.created_by)
                    if row.created_by is not None
                    else None
                ),
            )
            for row in rows
        ]


@dataclass(frozen=True)
class RestoreResult:
    """The outcome of a restore, so the edge can audit it.

    ``forced_corrupt`` is ``True`` only when an operator forced the restore of a
    known-corrupt backup over the integrity gate; ``corrupt_count`` is then the
    number of corrupt region files. A healthy restore is ``(False, 0)``.
    """

    forced_corrupt: bool
    corrupt_count: int


@dataclass(frozen=True)
class RestoreBackup:
    """Restore a backup into the authoritative copy (backup:restore, FR-BAK-4).

    Requires the server at rest: a hot replacement of a live working set is unsafe
    (REQUIREMENTS.md Section 6.9), so a running (or transitional) server is 409. The
    republish is atomic (Storage); the restored state hydrates on the next start.

    Integrity gate: the restore validates the extracted backup before publishing it. A
    corrupt backup (an uploaded one, say) is refused by default —
    :class:`BackupCorruptError` propagates and the backup is marked ``QUARANTINED`` so
    an operator does not unknowingly retry it; ``current`` is untouched. With
    ``force=True`` the operator override publishes the corrupt working set anyway, marks
    the backup ``QUARANTINED`` (it IS known-corrupt), and the returned
    :class:`RestoreResult` flags the forced corrupt restore so the edge audits who
    forced it.

    An ``UNREADABLE`` backup is refused up front with :class:`BackupUnreadableError`,
    ``force`` or not: its archive could not be read back at all, so the override has
    nothing to publish. The refusal reads the recorded verdict rather than the archive
    and leaves it unchanged — only an integrity sweep that reads the archive back in
    full revises it. A restore that is itself the first read to find the archive
    unreadable is refused the same way and records ``UNREADABLE``, the verdict the sweep
    would have reached, so the next attempt is refused up front. So is one that finds no
    archive in the store at all: the row exists, so it is not
    :class:`BackupNotFoundError`. A store that is not this database's holds none of its
    archives, and neither does one that goes away, as an fs root whose mount drops or a
    bucket that is gone. So a missing archive condemns the backup only while
    ``ownership`` says the store is this database's (STORAGE.md Section 4.3); otherwise
    the restore writes no verdict and raises :class:`BackupStorageUnavailableError`.

    A backup carries the working set as it was when the backup was taken, so the
    republished ``server.properties`` holds the platform-managed values of THAT moment —
    a ``server-port`` the server may since have been re-ported away from, a resource
    pack it no longer has assigned. The restore therefore re-applies the DB's values
    itself (:func:`apply_platform_properties`) before anything hydrates the restored
    copy; a backup that carries no ``server.properties`` at all gets one holding just
    those keys, rather than leaving the worker to fall back to 25565. The overrides the
    row stores follow the restored file (:meth:`_follow_properties`).

    The republished ``ops.json`` / ``whitelist.json`` are the backup's too, and a launch
    since the last group change may have cleared the mark that change left. The restore
    does not rewrite them. Right before the publish, it records the
    group-sync mark (:meth:`GroupRepository.mark_sync_pending`) for each kind that has a
    group attached at that moment, so the next start regenerates the file from the
    current union. A kind with no group attached gets no mark.

    After a successful restore, plugin rows are reconciled against the restored
    filesystem: orphan DB rows are dropped, unless client-only, ghost files are
    ingested, and shifted checksums are updated. The server's Bedrock port follows the
    reconciled rows: allocated for a Geyser, freed when none is left. The reconciliation
    and the properties re-apply both need ``file_store``; without one (``None``) both
    are skipped.

    The two are owed from the publish on, and a process killed there runs neither. So
    the marks above commit with the server's ``restore_incomplete``, which the last
    step clears. A store that then fails without publishing
    (:class:`BackupStorageUnavailableError`) clears it again, unless the server had it
    before the restore. A server left with it gets the steps from :meth:`finish`, at
    the next start of the API (:class:`FinishInterruptedRestores`) or, before that, of
    the server. The quarantine of a forced corrupt backup is not among them: the backup
    reads as before until a check or an unforced restore finds it corrupt again.

    The post-publication steps run for EVERY restore that published, a forced corrupt
    one included: a corrupt world region says nothing about the jars beside it. A
    restored plugin directory that cannot be listed raises
    :class:`PluginReconcileIncompleteError` with the rows untouched, and so does a
    listed jar that cannot be read. Any failure after the publish — a store failure past
    its flip, the quarantine write, and an error the lifecycle lock's hold raises on
    exit included (the real lock logs a lost session there instead of raising) —
    surfaces as :class:`BackupRestoreIncompleteError`, wrapping the step's own error and
    carrying the corrupt count of a forced corrupt backup that published, so the edge
    audits the force-restore whatever failed after it. A store that fails past its flip
    has published, so the steps still run over the restored working set; one of them
    failing is then the answer, with the store's failure logged. When the store could
    not confirm its flip, the error says so (``publication_unknown``).
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    ownership: StoreOwnership
    lifecycle_lock: LifecycleLock = NullLifecycleLock()
    file_store: FileStore | None = None
    cache: PluginCacheStore | None = None
    clock: Clock | None = None
    # The deployment's assignable Bedrock UDP window, or ``None`` when the Bedrock
    # deployment gate is off, as InstallPlugin and ImportServer take it: a Geyser the
    # plugin reconcile finds allocates the server's ``bedrock_port`` from it.
    bedrock_port_range: PortRange | None = None
    # The deployment's public base URL, which the restored ``resource-pack`` line
    # points at (the same value :class:`AssignResourcePack` writes).
    public_base_url: str = ""
    # Fills in ``rcon.password`` when the restored file has none; a non-empty one in the
    # backup is preserved. Injected so tests are deterministic.
    token_generator: Callable[[], str] = field(default=new_rcon_password)
    # Reads the rows whose manifest facts an older parser wrote again: the restored
    # files can hold a jar the last pass did not find.
    facts: PluginFactsRefresh | None = None

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        backup_id: BackupId,
        force: bool = False,
    ) -> RestoreResult:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the at-rest check, the Storage
        # republish, and the quarantine commit: a start that flips desired=running must
        # serialize with this restore, not race the ``current`` republish underneath it.
        # The lock spans the two transactions the at-rest check and the (re)publish
        # straddle. The corrupt count once Storage has published (``None`` before): the
        # lock's hold exits after the publish, so an error it raises on exit is a
        # post-publish failure too and keeps the restore's identity -- it never replaces
        # a step failure already on its way out. The real lock raises none for a lost
        # session; only another error from the hold's exit still reaches this.
        published: int | None = None
        incomplete: BackupRestoreIncompleteError | None = None
        partial: BackupRestorePartiallyPublishedError | None = None
        try:
            async with self.lifecycle_lock.hold(server_id) as lock:
                async with self.uow:
                    server = await load_server(self.uow, community_id, server_id)
                    backup = await self.uow.backups.get_by_id(backup_id)
                    if backup is None or backup.server_id != server_id:
                        raise BackupNotFoundError(str(backup_id.value))
                    if backup.health is BackupHealth.UNREADABLE:
                        raise BackupUnreadableError(str(backup_id.value))
                    storage_ref = backup.storage_ref
                if not server.is_quiescent():
                    raise server.not_quiescent_error(ServerNotStoppedError)
                keys = await self._platform_keys(server_id)
                owed = False

                async def before_publish() -> None:
                    nonlocal owed
                    await self._owe_steps(server_id)
                    owed = True
                    await lock.ensure_held()

                try:
                    # The store confirms the lock under its own per-server lock, after
                    # the slow staging and right before it publishes: a check here would
                    # leave the whole staging unguarded. What the restore owes from the
                    # publish on is recorded there too, so a restore refused earlier
                    # records nothing. One whose store fails between the two takes the
                    # server's mark back below; any other failure there leaves steps
                    # that are harmless over the prior set. Before that it hands over
                    # the staged server.properties, which the keys must not take past
                    # 4 MiB.
                    corrupt_count = await self.backup_store.restore(
                        community_id=community_id,
                        server_id=server_id,
                        storage_ref=storage_ref,
                        force=force,
                        fence=before_publish,
                        check_properties=(
                            None
                            if keys is None
                            else _properties_check(storage_ref, server, keys)
                        ),
                    )
                except RestoredPropertiesTooLargeError:
                    # Refused before the publish, for this server's keys as much as for
                    # the archive, so the backup is not marked: the sweep reads the
                    # archive alone.
                    _LOG.warning(
                        "restore of backup %s: its server.properties would be past "
                        "4 MiB once the platform keys are written to it; refused",
                        backup_id.value,
                    )
                    raise
                except BackupCorruptError:
                    # Refused restore (corrupt, no force): quarantine the backup so an
                    # operator sees it is corrupt, then re-raise for the edge to surface
                    # and audit. ``current`` was left untouched by Storage.
                    await self._mark_health(lock, backup_id, BackupHealth.QUARANTINED)
                    raise
                except BackupUnreadableError as exc:
                    # The restore was the read that found the archive's bytes gone.
                    # Record the verdict the sweep would have, so the next attempt is
                    # refused up front instead of re-reading the archive; a sweep that
                    # later reads it back sound revises it. The answer does not say why;
                    # the log does.
                    _LOG.warning(
                        "restore of backup %s: its archive cannot be restored "
                        "(%s); marking unreadable",
                        backup_id.value,
                        exc.why,
                    )
                    await self._mark_health(lock, backup_id, BackupHealth.UNREADABLE)
                    raise
                except BackupNotFoundError as exc:
                    # The row exists but its archive is gone from the store, the sweep's
                    # dangling row: nothing to restore, override or not. The sweep's
                    # verdict and the unreadable answer, so the next attempt is refused
                    # up front; only a row that does not exist is not found. Unless the
                    # store is not this database's, which answers NotFound for every
                    # archive: then the archive may be intact, and no verdict is
                    # written.
                    refusal = await self.ownership.refusal()
                    if refusal is not None:
                        _LOG.warning(
                            "restore of backup %s: its archive is missing, and no "
                            "verdict was written, since %s",
                            backup_id.value,
                            refusal,
                        )
                        raise BackupStorageUnavailableError(
                            str(server_id.value)
                        ) from exc
                    _LOG.warning(
                        "restore of backup %s: its archive is missing; marking "
                        "unreadable",
                        backup_id.value,
                    )
                    await self._mark_health(lock, backup_id, BackupHealth.UNREADABLE)
                    raise BackupUnreadableError(
                        storage_ref, why="the archive is missing"
                    ) from exc
                except BackupStorageUnavailableError:
                    # The store published nothing, so the steps the fence recorded are
                    # not owed: the server's mark, which the client modpack downloads
                    # refuse on, goes back to what it was. An earlier restore's mark
                    # stays. The group-sync marks stay too, harmless over the prior
                    # files.
                    if owed and not server.restore_incomplete:
                        try:
                            await self._disown_steps(lock, server_id)
                        except Exception:  # noqa: BLE001
                            _LOG.warning(
                                "a restore that published nothing could not take "
                                "back its restore_incomplete mark",
                                exc_info=True,
                                extra={"server_id": str(server_id.value)},
                            )
                    raise
                except BackupRestorePartiallyPublishedError as exc:
                    # The store published the backup, then failed before its restore
                    # returned, or cannot tell whether it published. The restored
                    # working set is (or may be) live, so the steps below still run over
                    # it; they are harmless over the prior one. The store's failure is
                    # raised once they have.
                    partial = exc
                    corrupt_count = exc.corrupt_count
                published = corrupt_count
                unconfirmed = isinstance(partial, BackupRestorePublicationUnknownError)
                # Published: the restored working set stands whatever fails from here
                # on, so every later step's failure carries the restore's identity —
                # above all a forced corrupt one, which the edge must still audit as the
                # force-restore it was.
                try:
                    await self._after_publish(
                        lock,
                        community_id=community_id,
                        server_id=server_id,
                        server=server,
                        backup_id=backup_id,
                        corrupt_count=corrupt_count,
                        keys=keys,
                    )
                except Exception as exc:
                    if partial is not None:
                        _LOG.warning(
                            "the store failed after publishing a restore",
                            exc_info=partial,
                            extra={"server_id": str(server_id.value)},
                        )
                    incomplete = BackupRestoreIncompleteError(
                        str(server_id.value),
                        cause=exc,
                        forced_corrupt_count=corrupt_count,
                        publication_unknown=unconfirmed,
                    )
                    raise incomplete from exc
                if partial is not None:
                    incomplete = BackupRestoreIncompleteError(
                        str(server_id.value),
                        cause=partial,
                        forced_corrupt_count=corrupt_count,
                        publication_unknown=unconfirmed,
                    )
                    raise incomplete from partial
                return RestoreResult(
                    forced_corrupt=corrupt_count > 0, corrupt_count=corrupt_count
                )
        except Exception as exc:
            if published is None or exc is incomplete:
                raise
            if incomplete is not None:
                _LOG.warning(
                    "releasing the lifecycle lock after an incomplete restore failed",
                    exc_info=exc,
                    extra={"server_id": str(server_id.value)},
                )
                raise incomplete
            raise BackupRestoreIncompleteError(
                str(server_id.value), cause=exc, forced_corrupt_count=published
            ) from exc

    async def _after_publish(
        self,
        lock: HeldLifecycleLock,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        server: Server,
        backup_id: BackupId,
        corrupt_count: int,
        keys: _PlatformKeys | None,
    ) -> None:
        if corrupt_count > 0:
            # Forced restore of a known-corrupt backup: it published, but the
            # backup IS corrupt, so quarantine it; the edge audits the forced
            # corrupt restore. Quarantine BEFORE the properties re-apply, so a
            # failure there cannot leave a known-corrupt backup unmarked.
            await self._mark_health(lock, backup_id, BackupHealth.QUARANTINED)
        await self._run_steps(
            lock,
            community_id=community_id,
            server_id=server_id,
            server=server,
            keys=keys,
        )

    async def finish(self, community_id: CommunityId, server_id: ServerId) -> None:
        """Run the steps a killed process left on the server, if it left any.

        Those are a restore's, or else those of the plugin changes that still owe their
        file (:func:`~.plugins.settle_owed_changes`), which a restore's steps end too.
        Nothing for a server that is not quiescent. A step that fails raises, and what
        is owed stays so.

        The steps read the working set. While ``ownership`` refuses (STORAGE.md
        Section 4.3), nothing tells whether the store holds this server's working set,
        and an absent ``mods/`` there would read as no mods. So then none runs and
        :class:`BackupStorageUnavailableError` is raised.
        """

        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
            if not server.is_quiescent():
                return
            refusal = await self.ownership.refusal()
            if refusal is not None:
                _LOG.warning(
                    "the steps an interrupted restore or plugin change left were not "
                    "run, with nothing changed, since %s",
                    refusal,
                    extra={"server_id": str(server_id.value)},
                )
                raise BackupStorageUnavailableError(str(server_id.value))
            if not server.restore_incomplete:
                await self._settle_plugins(lock, community_id, server)
                return
            await self._run_steps(
                lock,
                community_id=community_id,
                server_id=server_id,
                server=server,
                keys=await self._platform_keys(server_id),
            )
        _LOG.info(
            "finished the steps an interrupted backup restore had left",
            extra={"server_id": str(server_id.value)},
        )

    async def _settle_plugins(
        self, lock: HeldLifecycleLock, community_id: CommunityId, server: Server
    ) -> None:
        if self.file_store is None:
            return
        clock = self.clock
        async with self.uow:
            await settle_owed_changes(
                lock,
                uow=self.uow,
                file_store=self.file_store,
                now=clock.now() if clock else dt.datetime.now(dt.timezone.utc),
                community_id=community_id,
                server=server,
            )

    async def _owe_steps(self, server_id: ServerId) -> None:
        # The restored player files are the backup's, and a launch since may have
        # cleared the mark a later group change left. Owe every file a group manages to
        # the next start, which regenerates it from the current union; a kind no group
        # manages gets no mark.
        async with self.uow:
            groups = await self.uow.groups.list_groups_for_server(server_id)
            managed = {group.kind for group in groups}
            for kind in GroupKind:
                if kind in managed:
                    await self.uow.groups.mark_sync_pending([server_id], kind)
            await self.uow.servers.set_restore_incomplete(server_id, True)
            await self.uow.commit()

    async def _disown_steps(self, lock: HeldLifecycleLock, server_id: ServerId) -> None:
        # Another restore can set the mark once the lock is gone.
        await lock.ensure_held()
        async with self.uow:
            await self.uow.servers.set_restore_incomplete(server_id, False)
            await self.uow.commit()

    async def _run_steps(
        self,
        lock: HeldLifecycleLock,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        server: Server,
        keys: _PlatformKeys | None,
    ) -> None:
        # The properties re-apply is an in-place working-set write that relies on the
        # lock. The plugin reconcile, which rewrites rows from that working set, checks
        # again before its commit.
        await lock.ensure_held()
        properties = await self._reapply_platform_properties(
            community_id=community_id, server_id=server_id, server=server, keys=keys
        )
        if properties is not None:
            # The plugin reconcile below can write the whole row back.
            server = await self._follow_properties(lock, server, properties)
        # Reconcile plugin rows against the restored filesystem. A plugin change that a
        # killed process left is ended first, by what the restored files hold.
        if self.file_store is not None:
            await self._settle_plugins(lock, community_id, server)
            await _reconcile_plugins(
                lock,
                uow=self.uow,
                file_store=self.file_store,
                cache=self.cache,
                clock=self.clock,
                bedrock_port_range=self.bedrock_port_range,
                community_id=community_id,
                server_id=server_id,
                server=server,
            )
        await lock.ensure_held()
        async with self.uow:
            await self.uow.servers.set_restore_incomplete(server_id, False)
            await self.uow.commit()
        if self.facts is not None:
            self.facts.start(server_id)

    async def _mark_health(
        self, lock: HeldLifecycleLock, backup_id: BackupId, health: BackupHealth
    ) -> None:
        # A verdict is written under the lock, as the integrity sweep writes its own.
        await lock.ensure_held()
        async with self.uow:
            await self.uow.backups.update_health(backup_id, health)
            await self.uow.commit()

    async def _platform_keys(self, server_id: ServerId) -> _PlatformKeys | None:
        """The keys :meth:`_reapply_platform_properties` writes besides the row's
        port, or ``None`` when it writes none (no ``file_store``).

        Read before the publish, so the check of the staged file
        (:func:`_properties_check`) and the rewrite of the published one apply the same
        keys: the lifecycle lock held across both keeps the assignment row as it is.
        """

        if self.file_store is None:
            return None
        return _PlatformKeys(
            rcon_password=self.token_generator(),
            resource_pack=await assigned_resource_pack(
                self.uow, server_id=server_id, public_base_url=self.public_base_url
            ),
        )

    async def _reapply_platform_properties(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        server: Server,
        keys: _PlatformKeys | None,
    ) -> bytes | None:
        """Rewrite the restored ``server.properties`` platform keys, and return the
        file as written, ``None`` with no ``file_store``.

        The restore republished the backup's copy of the file verbatim, so every
        platform-managed key currently holds the value it had when the backup was taken.
        Re-apply what the DB says now: the tracked ``game_port``, the RCON keys, and the
        resource-pack keys from the assignment row (cleared when the server has none),
        as ``keys`` holds them. An absent file is written from empty, which yields a
        platform-keys-only file — the alternative would leave the worker falling back to
        25565. The store refused, before the publish, a file the keys would take past 4
        MiB, here or at the server's next start.

        A storage failure here surfaces as :class:`WorkingSetSeedFailedError` (503),
        the same posture the port ``PATCH`` and the import publish take: the world
        data IS restored, but the working set is not fully seeded, and re-running
        the restore heals it. Failing loudly beats returning success over a file
        that binds the wrong port.
        """

        if self.file_store is None or keys is None:
            return None
        try:
            current = await read_properties(
                self.file_store, community_id=community_id, server_id=server_id
            )
        except Exception as exc:
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc
        try:
            content = apply_platform_properties(
                current if current is not None else b"",
                game_port=server.game_port,
                rcon_password=keys.rcon_password,
                resource_pack=keys.resource_pack,
            )
            # server.properties: a fixed root name the member-name rule admits, so this
            # write does not ask it.
            await self.file_store.write_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=_PROPERTIES_REL_PATH,
                content=content,
            )
        except Exception as exc:
            _LOG.warning(
                "re-applying the platform-managed server.properties keys after a "
                "restore failed (%s); the restored file may bind a stale port",
                log_cause(exc),
                extra={"server_id": str(server_id.value)},
            )
            raise WorkingSetSeedFailedError(str(server_id.value)) from exc
        return content

    async def _follow_properties(
        self, lock: HeldLifecycleLock, server: Server, properties: bytes
    ) -> Server:
        """Make the stored overrides say what the restored file says
        (:func:`~.manage_server.config_after_restore`), and return the row as it is
        then.

        Else Settings would show the overrides from before the restore, and the next
        save of one would write them all over the restored file.
        """

        async with self.uow:
            server = await load_server(self.uow, server.community_id, server.id)
            # The file can be 4 MiB, so it is parsed on a thread.
            config = await asyncio.to_thread(
                config_after_restore,
                server.config,
                properties,
                mc_version=server.mc_version,
            )
            if config != server.config:
                server.config = config
                if self.clock is not None:
                    server.updated_at = self.clock.now()
                await lock.ensure_held()
                await self.uow.servers.update(server)
                await self.uow.commit()
        return server


@dataclass(frozen=True)
class FinishInterruptedRestores:
    """Finish the restores and the plugin changes a killed API left
    (:meth:`RestoreBackup.finish`).

    Run once at the API's start. A server whose steps fail stays marked, and its own
    next start runs them again.
    """

    uow: UnitOfWork
    finish: Callable[[CommunityId, ServerId], Awaitable[None]]

    async def __call__(self) -> None:
        try:
            async with self.uow:
                servers = await self.uow.servers.list_all()
                owing = await self.uow.plugins.servers_with_owed_changes()
        except Exception:  # noqa: BLE001 - each server's start finishes its own
            _LOG.exception("could not look up the servers with unfinished changes")
            return
        for server in servers:
            if not server.restore_incomplete and server.id not in owing:
                continue
            try:
                await self.finish(server.community_id, server.id)
            except Exception:  # noqa: BLE001 - the server's next start tries again
                _LOG.exception(
                    "could not finish an interrupted backup restore or plugin change; "
                    "the server's next start tries again",
                    extra={"server_id": str(server.id.value)},
                )


@dataclass(frozen=True)
class _PlatformKeys:
    """What a restore's properties re-apply writes besides the row's port: the
    ``rcon.password`` it fills in, and the assigned pack."""

    rcon_password: str
    resource_pack: ResourcePackProperties | None


def _properties_check(
    storage_ref: str, server: Server, keys: _PlatformKeys
) -> Callable[[bytes | None], Awaitable[None]]:
    """The check a restore hands the store for its staged root ``server.properties``.

    It raises :class:`RestoredPropertiesTooLargeError` when the file, ``keys`` and
    ``server``'s port re-applied, would be past 4 MiB, the most the Worker reads and
    writes at start, as published or once that start has written its seed
    (:func:`platform_properties_fit`), so the store publishes nothing. It parses the
    file twice, up to about 2 s at 4 MiB when measured, so it is judged on a thread.
    """

    async def check(content: bytes | None) -> None:
        fits = await asyncio.to_thread(
            platform_properties_fit,
            b"" if content is None else content,
            game_port=server.game_port,
            rcon_password=keys.rcon_password,
            resource_pack=keys.resource_pack,
        )
        if not fits:
            raise RestoredPropertiesTooLargeError(
                storage_ref,
                why="its server.properties would be past 4 MiB once the platform "
                "keys are written to it",
                refusal=_PROPERTIES_PAST_THE_CAP,
            )

    return check


async def _reconcile_plugins(
    lock: HeldLifecycleLock,
    *,
    uow: UnitOfWork,
    file_store: FileStore,
    cache: PluginCacheStore | None,
    clock: Clock | None,
    bedrock_port_range: PortRange | None,
    community_id: CommunityId,
    server_id: ServerId,
    server: Server,
) -> None:
    """Reconcile ``server_plugin`` rows against the restored filesystem.

    After a backup restore replaces the working set, plugin rows may be stale. The
    import of an archive with no descriptor runs it too, on a server with no rows, so
    its jars are all ghosts:

    1. **Orphans** -- DB rows whose ``rel_path`` file no longer exists on disk. Deleted,
       unless client-only.
    2. **Ghosts** -- ``.jar`` files on disk with no matching DB row. Ingested
       with manifest parsing, on a side that keeps the jar in the working set
       (:func:`_restored_side`).
    3. **Shifted** -- DB rows where the file exists but its checksum changed. Updated
       with new checksums and re-parsed manifest metadata. The row keeps its source and
       project. One that recorded its jar's SHA-512 takes the version that a plugin of
       its project records for the restored jar; with none, it names no version, so the
       update check offers the project's latest. One that recorded no SHA-512 cannot
       tell whether its jar changed, and keeps its version. A jar the plugin cache
       cannot store leaves its row as it was, less the ``sha256`` that named the old
       jar. A later restore stores the jar it finds: as a shift, or, for the jar the
       row's checksum names, as a row with no blob. Its side is taken as a ghost's,
       unless the row was client-only.
    4. **Client-only** -- a row that was client-only before the restore, and that the
       steps above leave so, holds no working-set file, as :class:`SetPluginSide`
       leaves it: its jar is removed after the commit, so the server does not load it.
       It is removed only when the plugin cache holds the row's blob whole, read to
       its end and hashed, from which a later side change to server puts the file
       back. With no cache store (the ``fs`` backends), or a blob the cache does not
       hold, holds with other bytes or cannot serve to its end, the jar is the only
       copy and stays. Such a row matches its jar with or without the
       ``.disabled`` suffix, so a backup that holds the jar under its other name does
       not add a second row. A row whose jar step 3 finds is no longer client-only
       takes the jar's name, and its enabled state from that name, whichever name
       matched it.
    5. **Bedrock port** -- the server's ``bedrock_port`` follows the rows the steps
       above leave, through the code an install, an import and an uninstall use: a
       Geyser among them allocates a port from ``bedrock_port_range`` when the server
       holds none, and a held port is freed when no Geyser is left. A server that keeps
       Geyser keeps its port. The port commits with the rows.

    Steps 2 and 3 write each jar they store into the plugin cache even when the cache
    already holds its blob, which restarts the blob's store time for the plugin-cache
    GC. Once the rows have committed, each blob they stored is checked, and one the GC
    took in between is stored again from its jar. One that cannot be leaves its rows
    naming no blob, as a failed store in step 3 does. A store outage stops the check,
    and leaves the rows of the blobs it had not settled as they are.

    A ghost whose ingestion fails is logged and skipped, and a jar whose manifest cannot
    be read, a ghost or a shifted one, leaves its row with empty manifest fields (the
    restore must not fail for a bad jar). A listed jar gone by its read (the typed miss)
    is skipped too. Opening a jar parses its whole zip directory, so each manifest is
    parsed on the archive-validation pool. Each jar's SHA-512 runs off the event loop
    too.

    The listing of the content directory is the evidence every step above rests on, so
    only the typed miss (:class:`ServerFileNotFoundError`) reads as "no jars". Any other
    failure to list it — a store outage, an I/O or permission error — raises
    :class:`PluginReconcileIncompleteError` before a single row is touched: treating an
    unread directory as an empty one would delete every tracked row, provenance
    included, while the jars were still there. A listed jar whose read fails any other
    way raises it too: the jar is not known to be bad, only unread, so skipping it would
    report a partial reconciliation as complete. The transaction is discarded, not
    committed.

    The commit rewrites rows from the restored working set, so it runs only after
    ``lock`` confirms the lifecycle lock is still held: the listing and the jar reads
    before it can take long on a large modpack.
    """

    try:
        content_dir = content_dir_for_server_type(server.server_type)
    except UnsupportedPluginServerTypeError:
        return  # Vanilla: no plugin content directory.

    async with uow:
        db_plugins = await uow.plugins.list_for_server(server_id)

        # Scan the content directory for .jar (and .jar.disabled) files on disk after
        # restore. Disabled plugins use a ``.jar.disabled`` suffix, so both must be
        # included to avoid deleting disabled plugin rows as orphans.
        try:
            entries = await file_store.list_dir(
                community_id=community_id, server_id=server_id, rel_path=content_dir
            )
        except ServerFileNotFoundError:
            entries = []  # No content directory in the restored working set.
        except Exception as exc:
            _LOG.warning(
                "plugin reconcile: could not list %s after a restore; plugin rows "
                "left unreconciled",
                content_dir,
                extra={"server_id": str(server_id.value)},
            )
            raise PluginReconcileIncompleteError(str(server_id.value)) from exc

        disk_jars: set[str] = set()
        for entry in entries:
            if entry.kind is FileEntryKind.DIRECTORY:
                continue
            lower = entry.name.lower()
            if lower.endswith(".jar") or lower.endswith(".jar.disabled"):
                disk_jars.add(f"{content_dir}/{entry.name}")

        # The jar on disk each row tracks, by the row's rel_path. A client-only row
        # matches its jar with or without the ``.disabled`` suffix: SetPluginSide leaves
        # the row its clean path, while the backup may hold the jar under its disabled
        # name, or the other way round.
        jar_of = {p.rel_path: p.rel_path for p in db_plugins if p.rel_path in disk_jars}
        unmatched = {
            strip_disabled_suffix(path): path
            for path in sorted(disk_jars.difference(jar_of))
        }
        for plugin in db_plugins:
            if plugin.side == "client" and plugin.rel_path not in jar_of:
                path = unmatched.pop(strip_disabled_suffix(plugin.rel_path), None)
                if path is not None:
                    jar_of[plugin.rel_path] = path
        matched = set(jar_of.values())

        changed = False
        # The blobs stored below, each with the jar it was read from.
        stored: dict[str, str] = {}

        # 1. Drop orphans: DB rows whose file is gone.  Client-only plugins (side ==
        #    "client") are excluded: they have no working-set file, so they cannot be
        #    matched against the restored filesystem.
        for plugin in db_plugins:
            if plugin.side == "client":
                continue
            if plugin.rel_path not in disk_jars:
                await uow.plugins.delete(plugin.id)
                changed = True

        # 2. Ingest ghosts: files on disk with no DB row.
        for jar_path in sorted(disk_jars):
            if jar_path in matched:
                continue
            jar_bytes = await _read_listed_jar(
                file_store,
                community_id=community_id,
                server_id=server_id,
                rel_path=jar_path,
            )
            if jar_bytes is None:
                continue
            try:
                # In a savepoint, so a refused INSERT (a racing install taking this
                # path, the server deleted mid-restore) discards only this jar. Left
                # unscoped, the refusal would deactivate the transaction and every later
                # statement would fail with a PendingRollbackError naming an innocent
                # jar.
                async with uow.savepoint():
                    sha256 = await _ingest_ghost(
                        uow=uow,
                        cache=cache,
                        clock=clock,
                        community_id=community_id,
                        server=server,
                        server_id=server_id,
                        content_dir=content_dir,
                        jar_path=jar_path,
                        jar_bytes=jar_bytes,
                    )
            except Exception:  # noqa: BLE001
                _LOG.warning(
                    "plugin reconcile: failed to ingest %s; skipping", jar_path
                )
                continue
            if sha256 is not None:
                stored[sha256] = jar_path
            changed = True

        # 3. Update shifted records: file exists but checksum changed.
        for plugin in db_plugins:
            disk_path = jar_of.get(plugin.rel_path)
            if disk_path is None:
                continue  # Already deleted as orphan, or client-only with no jar.
            jar_bytes = await _read_listed_jar(
                file_store,
                community_id=community_id,
                server_id=server_id,
                rel_path=disk_path,
            )
            if jar_bytes is None:
                continue
            new_checksum = (
                await asyncio.to_thread(hashlib.sha512, jar_bytes)
            ).hexdigest()
            unchanged = new_checksum == plugin.checksum_sha512
            # An unchanged jar is stored only for a row that names no blob, as a failed
            # put below leaves it.
            if unchanged and (cache is None or plugin.sha256 is not None):
                continue
            if cache is not None:
                try:
                    plugin.sha256 = await ingest_into_cache(
                        cache, jar_bytes, rewrite=True
                    )
                    stored[plugin.sha256] = disk_path
                except Exception:  # noqa: BLE001
                    # The row's blob is the old jar's, which a later write from the
                    # cache would put over the restored one. The row names no blob
                    # instead, and keeps its old checksum, so a later restore stores
                    # whichever jar it finds.
                    _LOG.warning(
                        "plugin reconcile: could not store %s in the plugin "
                        "cache; its row is left for the next restore",
                        plugin.rel_path,
                        extra={"server_id": str(server_id.value)},
                    )
                    plugin.sha256 = None
                    if clock is not None:
                        plugin.updated_at = clock.now()
                    await uow.plugins.update(plugin)
                    changed = True
                    continue
            if unchanged:
                if clock is not None:
                    plugin.updated_at = clock.now()
                await uow.plugins.update(plugin)
                changed = True
                continue
            # Content changed: update checksums and re-parse manifest.
            # A row that records its jar's SHA-512 names that jar's version, so other
            # bytes take the version a plugin of the row's project, in this community,
            # records for them, or none. A row that records no SHA-512 cannot tell
            # whether its jar changed, and keeps its version.
            if plugin.checksum_sha512 is not None:
                found = (
                    None
                    if plugin.source_project_id is None
                    else await uow.plugins.find_catalog_version_by_sha512(
                        new_checksum,
                        community_id=community_id,
                        source=plugin.source,
                        project_id=plugin.source_project_id,
                    )
                )
                plugin.source_version_id, plugin.version_number = found or (None, None)
            plugin.checksum_sha512 = new_checksum
            plugin.size_bytes = len(jar_bytes)
            was_client = plugin.side == "client"
            try:
                loader = modrinth_loader_for_server_type(server.server_type)
                manifest = await run_archive_validation(
                    parse_manifest_at_ingest, jar_bytes, loader=loader
                )
                plugin.mod_identifier = manifest.mod_identifier or None
                plugin.provides = manifest.provides
                plugin.aliases = manifest.aliases
                plugin.provided_versions = manifest.provided_versions
                plugin.dependencies = manifest.dependencies
                plugin.mc_versions = manifest.mc_versions
                plugin.side = _restored_side(manifest.side, was_client=was_client)
                plugin.mod_sides = manifest.mod_sides
                plugin.manifest_parser = manifest.parser
            except Exception:  # noqa: BLE001
                plugin.manifest_parser = None  # the fields are the old jar's
            if was_client and plugin.side != "client":
                # No longer client-only, the row now holds a working-set file. It names
                # the jar as restored, and is enabled as that name says, whichever name
                # matched it.
                plugin.rel_path = disk_path
                plugin.enabled = strip_disabled_suffix(disk_path) == disk_path
            if clock is not None:
                plugin.updated_at = clock.now()
            await uow.plugins.update(plugin)
            changed = True

        # 4. Client-only rows whose jar the restore put in the working set.
        client_rows = [
            (plugin, jar_of[plugin.rel_path])
            for plugin in db_plugins
            if plugin.side == "client" and plugin.rel_path in jar_of
        ]

        # 5. The Bedrock port follows the rows the steps above leave, as an install, an
        #    import and an uninstall move it.
        port = server.bedrock_port
        now = clock.now() if clock is not None else dt.datetime.now(dt.timezone.utc)
        for row in await uow.plugins.list_for_server(server_id):
            await allocate_bedrock_port_if_geyser(
                uow, server=server, plugin=row, port_range=bedrock_port_range, now=now
            )
        await release_bedrock_port_if_no_geyser(uow, server=server, now=now)
        changed = changed or server.bedrock_port != port

        if changed:
            await lock.ensure_held()
            await uow.commit()

    lost: set[str] = set()
    if cache is not None and stored:
        lost = await _store_again_if_gone(
            lock,
            uow=uow,
            file_store=file_store,
            cache=cache,
            clock=clock,
            community_id=community_id,
            server_id=server_id,
            stored=stored,
        )

    client_jars: list[str] = []
    for plugin, jar_path in client_rows:
        if (
            cache is not None
            and plugin.sha256 is not None
            and plugin.sha256 not in lost
            and await _holds_blob(cache, plugin.sha256)
        ):
            client_jars.append(jar_path)
        else:
            _LOG.info(
                "plugin reconcile: the plugin cache holds no copy of client-only "
                "%s; its jar stays in the working set",
                jar_path,
                extra={"server_id": str(server_id.value)},
            )
    if client_jars:
        await lock.ensure_held()
    for jar_path in client_jars:
        try:
            await file_store.delete_file(
                community_id=community_id,
                server_id=server_id,
                rel_path=jar_path,
                keep_version=False,
            )
        except ServerFileNotFoundError:
            pass


async def _store_again_if_gone(
    lock: HeldLifecycleLock,
    *,
    uow: UnitOfWork,
    file_store: FileStore,
    cache: PluginCacheStore,
    clock: Clock | None,
    community_id: CommunityId,
    server_id: ServerId,
    stored: dict[str, str],
) -> set[str]:
    """Store again each blob of ``stored`` that the cache no longer holds.

    A committed row keeps its blob from the plugin-cache GC, which re-reads the rows
    before each delete, but a pass that made that read, and the one of the blob's
    store time, before the reconcile wrote the blob can still delete it. So each blob
    the reconcile stored is checked once its rows have committed, and one the cache
    answers is gone is stored again from the jar it was read from. One that cannot be
    leaves its rows naming no blob, as a failed store before the commit does, so a
    later restore stores the jar again. A store outage says nothing about a blob, so
    it stops the check and leaves the rows of the blobs not yet settled as they are:
    each further call would wait out the same refusal under the lifecycle lock.
    Returns the blobs that could not be stored again.
    """

    lost: set[str] = set()
    for sha256, jar_path in stored.items():
        try:
            if await holds_blob(cache, sha256):
                continue
        except PluginCacheStorageUnavailableError:
            _LOG.warning(
                "plugin reconcile: the plugin cache could not be reached to check "
                "the blob of %s; the check is stopped and the rows are left as "
                "they are",
                jar_path,
                exc_info=True,
                extra={"server_id": str(server_id.value)},
            )
            break
        try:
            jar_bytes = await file_store.read_file(
                community_id=community_id, server_id=server_id, rel_path=jar_path
            )
            await ingest_into_cache(cache, jar_bytes)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning(
                "plugin reconcile: the plugin cache lost the blob of %s and could "
                "not store it again; its row is left for the next restore",
                jar_path,
                exc_info=True,
                extra={"server_id": str(server_id.value)},
            )
            lost.add(sha256)
            if isinstance(
                exc,
                (PluginCacheStorageUnavailableError, ServerFileStorageUnavailableError),
            ):
                break
    if not lost:
        return lost
    await lock.ensure_held()
    async with uow:
        for plugin in await uow.plugins.list_for_server(server_id):
            if plugin.sha256 in lost:
                plugin.sha256 = None
                if clock is not None:
                    plugin.updated_at = clock.now()
                await uow.plugins.update(plugin)
        await uow.commit()
    return lost


async def _holds_blob(cache: PluginCacheStore, sha256: str) -> bool:
    """Whether ``cache`` can serve the blob ``sha256`` whole."""

    try:
        return await holds_intact_blob(cache, sha256)
    except PluginCacheStorageUnavailableError:
        return False


async def _read_listed_jar(
    file_store: FileStore,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    rel_path: str,
) -> bytes | None:
    """Read a jar the listing named; ``None`` if it is gone by now.

    Any other failure is a read that never happened, not a bad jar, so it raises
    :class:`PluginReconcileIncompleteError`, as a failed listing does.
    """

    try:
        return await file_store.read_file(
            community_id=community_id, server_id=server_id, rel_path=rel_path
        )
    except ServerFileNotFoundError:
        _LOG.warning("plugin reconcile: %s is gone; skipping", rel_path)
        return None
    except Exception as exc:
        _LOG.warning(
            "plugin reconcile: could not read %s after a restore; plugin rows "
            "left unreconciled",
            rel_path,
            extra={"server_id": str(server_id.value)},
        )
        raise PluginReconcileIncompleteError(str(server_id.value)) from exc


async def _ingest_ghost(
    *,
    uow: UnitOfWork,
    cache: PluginCacheStore | None,
    clock: Clock | None,
    community_id: CommunityId,
    server: Server,
    server_id: ServerId,
    content_dir: str,
    jar_path: str,
    jar_bytes: bytes,
) -> str | None:
    """Create a new plugin row for a ghost file on disk; return the blob it stored.

    The user did not type the file's name, so it gets the catalog's treatment: each
    character the upload rule refuses is replaced with ``_``, and a name the plugin
    upload's rule still refuses, one over 246 bytes, is :class:`InvalidFilePathError`,
    which skips the jar. The row's ``rel_path`` names the file on disk, so it is kept as
    it is, and is held to the same 246 bytes, less a ``.disabled`` it carries: a disable
    renames the file to ``<name>.disabled``, so a name sanitizing shortened under the
    bound from over it skips the jar too.
    """

    raw_name = jar_path.removeprefix(f"{content_dir}/")
    # A .jar.disabled file is a disabled plugin; strip the suffix for the
    # clean filename and derive enabled from it.
    disabled = raw_name.lower().endswith(".jar.disabled")
    clean_name = strip_disabled_suffix(raw_name) if disabled else raw_name
    filename = sanitize_plugin_filename(clean_name)
    if not is_valid_plugin_filename(filename):
        raise InvalidFilePathError(f"ghost jar name cannot name a plugin: {filename!r}")
    if len(clean_name.encode("utf-8")) > MAX_PLUGIN_FILENAME_BYTES:
        raise InvalidFilePathError(f"ghost jar name is too long: {raw_name!r}")
    loader_type = loader_type_for_server_type(server.server_type)
    loader = modrinth_loader_for_server_type(server.server_type)
    manifest = await run_archive_validation(
        parse_manifest_at_ingest, jar_bytes, loader=loader
    )
    checksum = (await asyncio.to_thread(hashlib.sha512, jar_bytes)).hexdigest()

    sha256: str | None = None
    if cache is not None:
        sha256 = await ingest_into_cache(cache, jar_bytes, rewrite=True)

    ts = clock.now() if clock is not None else dt.datetime.now(dt.timezone.utc)

    # Recover provenance by checksum: a restored filesystem carries jars, not the DB
    # rows that recorded their origin, so a catalog-installed jar re-ingested here would
    # otherwise be asserted LOCAL and drop out of update checking. Match its checksum
    # against the catalog installs on this community's servers to restore source /
    # source_project_id; on a miss, mark it UNKNOWN rather than silently claiming a
    # manual upload. Another community's rows are not read: they would let that
    # community choose the project this jar updates from, and show this one what that
    # one installed.
    recovered = await uow.plugins.find_catalog_provenance_by_sha512(
        checksum, community_id=community_id
    )
    if recovered is not None:
        source, source_project_id, source_version_id, version_number = recovered
    else:
        source = PluginSource.UNKNOWN
        source_project_id = None
        source_version_id = None
        version_number = None

    plugin = ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=jar_path,
        filename=filename,
        # Neither the mod id nor the file's name was typed by the user, so a name the
        # display-name rule refuses is made to fit it.
        display_name=fitted_display_name(
            manifest.mod_identifier or "", filename=filename
        ),
        description=None,
        loader_type=loader_type,
        source=source,
        source_project_id=source_project_id,
        source_version_id=source_version_id,
        version_number=version_number,
        checksum_sha512=checksum,
        sha256=sha256,
        size_bytes=len(jar_bytes),
        enabled=not disabled,
        installed_by=None,
        created_at=ts,
        updated_at=ts,
        mod_identifier=manifest.mod_identifier or None,
        provides=manifest.provides,
        aliases=manifest.aliases,
        provided_versions=manifest.provided_versions,
        dependencies=manifest.dependencies,
        mc_versions=manifest.mc_versions,
        side=_restored_side(manifest.side, was_client=False),
        mod_sides=manifest.mod_sides,
        manifest_parser=manifest.parser,
    )
    await uow.plugins.add(plugin)
    return sha256


def _restored_side(declared: PluginSide, *, was_client: bool) -> PluginSide:
    """The side of a row whose jar the restored content directory holds.

    The side the jar's manifest declares, except that a manifest alone never makes a
    row client-only, which would take the jar out of the working set: only a row that
    was client-only before the restore stays so, and a jar that declares itself for
    clients only is otherwise kept for ``both``. The server the files come from had
    the jar in its content directory, and Fabric Loader, which does not load such a
    jar, still does not start a server whose mod depends on it while the jar is
    absent.
    """

    if declared == "client" and not was_client:
        return "both"
    return declared


@dataclass(frozen=True)
class DeleteBackup:
    """Delete a backup's archive then its metadata row (backup:delete).

    Archive first, metadata last (see module docstring): a crash between the two
    leaves a metadata row whose archive is gone (re-deletable, but not harmless
    until then), never an orphaned archive with no row to find it by. Storage
    delete is idempotent.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        backup_id: BackupId,
    ) -> None:
        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the archive delete and the row
        # delete: a concurrent restore that republishes from this same backup, or a
        # delete-server pruning the working set, must serialize with the archive removal
        # rather than race it across the two transactions.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                await load_server(self.uow, community_id, server_id)
                backup = await self.uow.backups.get_by_id(backup_id)
                if backup is None or backup.server_id != server_id:
                    raise BackupNotFoundError(str(backup_id.value))
                storage_ref = backup.storage_ref
            await _delete_archive_then_row(
                self.uow,
                self.backup_store,
                lock,
                community_id=community_id,
                server_id=server_id,
                backup_id=backup_id,
                storage_ref=storage_ref,
            )


async def _delete_archive_then_row(
    uow: UnitOfWork,
    backup_store: BackupArchiveStore,
    lock: HeldLifecycleLock,
    *,
    community_id: CommunityId,
    server_id: ServerId,
    backup_id: BackupId,
    storage_ref: str,
) -> None:
    """Delete a backup's archive first, then its metadata row (module docstring).

    :class:`DeleteBackup` and the retention prune (:class:`PruneScheduledBackups`) both
    run through here, each under the per-server lifecycle lock it already holds. The
    dangling-row repair (:class:`DeleteDanglingBackups`) deletes the row only, of a
    backup whose archive the store reports missing. The archive delete is idempotent, so
    a crash between the two leaves a re-deletable dangling row (not harmless until then,
    see the module docstring), never an orphaned archive. Both run only once ``lock``
    confirms the lifecycle lock is still held.
    """

    await lock.ensure_held()
    await backup_store.delete(
        community_id=community_id,
        server_id=server_id,
        storage_ref=storage_ref,
    )
    async with uow:
        await uow.backups.delete(backup_id)
        await uow.commit()


@dataclass(frozen=True)
class PruneScheduledBackups:
    """Prune ``source=scheduled`` backups per the server's retention policy.

    Loads the server's persisted ``backup_retention`` policy and deletes the
    scheduled rows the pure :func:`backups_to_prune` selection names — manual /
    uploaded / event rows are never candidates. A server without a policy (or,
    defensively, with a malformed persisted one) is a no-op.

    Before the selection ranks them, the scheduled rows with a NULL ``size_bytes`` are
    sized the way the listing sizes them (:func:`_backfill_null_sizes`), with no unit of
    work open, and their sizes recorded: a legacy row whose archive exists then ranks as
    the sized row it is. A row whose archive the store reports missing stays NULL, so it
    ranks last, and the pass does not delete it even when the policy selects it: a
    NotFound that was false, from a store that flapped, would take the real archive with
    the row. The next pass HEADs it again. A row whose archive is truly gone therefore
    stays until the dangling-row repair (:class:`DeleteDanglingBackups`) removes it or a
    user deletes it by hand (:class:`DeleteBackup`: the archive delete is idempotent, so
    the row delete follows). Any other store failure stops the prune before it selects
    or deletes anything, with a WARNING that names the backup, rather than rank on
    partial information; the next run retries.

    Before each deletion the prune reads the policy again, in a unit of work of its own,
    so a policy saved or cleared during the prune applies from its next deletion: it
    deletes a row only while the policy then stored, applied to the rows left, selects
    it, and it stops once the server has no policy. It never deletes a row it did not
    select at the start, so the rows a stricter policy saved meanwhile adds are left to
    the prune that write starts (:class:`RetentionPrunes`). A write committed after a
    re-read does not stop the deletion that re-read let through.

    Runs under the same per-server :class:`LifecycleLock` that :class:`RestoreBackup` /
    :class:`DeleteBackup` hold, so a backup can never be deleted while a restore of it
    is in flight; each deletion reuses the archive-first/row-last
    :func:`_delete_archive_then_row` core. Each deletion is audited post-commit as
    ``backup:delete`` with actor ``None`` (no operator is behind a retention prune); the
    retention cause is logged. Each deletion is isolated: one that fails is logged at
    WARNING and audited as ``backup:delete`` with outcome ``error``, its row stays for
    the next run, and the prune goes on with the next row. It returns the rows it
    deleted, with a WARNING when a deletion failed. A lost lifecycle lock
    is not isolated: it stops the prune. Prune emits nothing on the notification stream,
    and its triggers (the schedule runner, the policy write) isolate a prune failure so
    it never fails the operation that fired it.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    audit: AuditRecorder
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> list[Backup]:
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                server = await load_server(self.uow, community_id, server_id)
                rows = await self.uow.backups.list_for_server(server_id)
            policy = _stored_policy(server)
            if policy is None:
                return []
            scheduled = [b for b in rows if b.source is BackupSource.SCHEDULED]
            sizes: dict[BackupId, int] = {}
            # One row at a time, so the WARNING names the backup the store failed on:
            # the error itself may name no key.
            for backup in scheduled:
                try:
                    sizes |= await _probe_null_sizes(
                        self.backup_store, community_id, server_id, [backup]
                    )
                except Exception as exc:
                    _LOG.warning(
                        "retention prune of server %s stopped before selecting "
                        "anything: NULL-size scheduled backup %s (storage_ref "
                        "%s) could not be sized (%s: %s), and the ranking needs "
                        "its size. The next run retries.",
                        server_id.value,
                        backup.id.value,
                        backup.storage_ref,
                        type(exc).__name__,
                        exc,
                    )
                    raise
            await _record_sizes(self.uow, sizes)
            # A row still NULL here is one whose HEAD answered NotFound in this pass.
            # That answer can be false, from a store that flapped, so the row is left
            # out of this pass's deletions; the next pass HEADs it again.
            pruned = [
                b
                for b in backups_to_prune(policy, scheduled)
                if b.size_bytes is not None
            ]
            deleted: list[Backup] = []
            failed = 0
            # What the policy selects changes only with the policy: deleting a row it
            # selects leaves the rows it keeps as they were.
            selected = {b.id for b in pruned}
            for backup in pruned:
                # A unit of work of its own, so the read sees the latest committed
                # policy. Scheduled backups are added and deleted only under the
                # lifecycle lock, so the rows left are the ones listed less the ones
                # deleted.
                async with self.uow:
                    current = _stored_policy(
                        await load_server(self.uow, community_id, server_id)
                    )
                if current != policy:
                    _LOG.info(
                        "retention prune of server %s: its policy changed from %s to "
                        "%s during the prune; from here on the prune deletes only "
                        "what the new policy selects",
                        server_id.value,
                        policy.to_json(),
                        None if current is None else current.to_json(),
                    )
                    if current is None:
                        break
                    policy = current
                    gone = {b.id for b in deleted}
                    selected = {
                        b.id
                        for b in backups_to_prune(
                            policy, [b for b in scheduled if b.id not in gone]
                        )
                    }
                if backup.id not in selected:
                    continue
                try:
                    await _delete_archive_then_row(
                        self.uow,
                        self.backup_store,
                        lock,
                        community_id=community_id,
                        server_id=server_id,
                        backup_id=backup.id,
                        storage_ref=backup.storage_ref,
                    )
                except LifecycleLockLostError:
                    # No later deletion is safe without the lock.
                    raise
                except Exception:
                    # One row's failure must not stop the others.
                    _LOG.warning(
                        "retention prune: scheduled backup %s of server %s "
                        "(storage_ref %s) could not be deleted; its row stays "
                        "and the next run retries it",
                        backup.id.value,
                        server_id.value,
                        backup.storage_ref,
                        exc_info=True,
                    )
                    await self.audit.record(
                        AuditEvent(
                            operation=BACKUP_DELETE,
                            outcome=Outcome.ERROR,
                            actor_id=None,
                            community_id=community_id.value,
                            target_type=TARGET_BACKUP,
                            target_id=backup.id.value,
                        )
                    )
                    failed += 1
                    continue
                deleted.append(backup)
                _LOG.info(
                    "retention prune: deleted scheduled backup %s of server %s "
                    "(created %s, health %s, policy %s)",
                    backup.id.value,
                    server_id.value,
                    backup.created_at.isoformat(),
                    backup.health.value,
                    policy.to_json(),
                )
                await self.audit.record(
                    AuditEvent(
                        operation=BACKUP_DELETE,
                        outcome=Outcome.SUCCESS,
                        actor_id=None,
                        community_id=community_id.value,
                        target_type=TARGET_BACKUP,
                        target_id=backup.id.value,
                    )
                )
            if failed:
                _LOG.warning(
                    "retention prune of server %s was partial: deleted %d of the "
                    "%d scheduled backups it selected; the next run retries the "
                    "rest",
                    server_id.value,
                    len(deleted),
                    len(deleted) + failed,
                )
            return deleted


def _stored_policy(server: Server) -> RetentionPolicy | None:
    """The server's retention policy, or ``None`` when it has none to prune by."""

    if server.backup_retention is None:
        return None
    try:
        return RetentionPolicy.from_json(server.backup_retention)
    except InvalidRetentionPolicyError:
        # Should be impossible (the write path validates), but if a bad value
        # slips in, skip rather than prune the wrong set; log it for an operator
        # to fix.
        _LOG.warning(
            "server %s has an invalid backup retention policy; skipping prune",
            server.id.value,
        )
        return None


@dataclass(frozen=True)
class DanglingBackups:
    """What a :class:`DeleteDanglingBackups` pass found.

    ``dangling`` holds the rows whose archive the store reported missing, which an
    applied pass deleted. ``skipped_store_error`` holds the rows whose size HEAD failed
    any other way, which got no verdict, and ``skipped_busy`` the rows whose server's
    lifecycle lock stayed held past its wait budget. A re-run checks both kinds of
    skipped row again. ``communities`` maps each server scanned to its community, the
    other half, with a row's ``storage_ref``, of where its archive is.
    """

    servers_scanned: int
    dangling: tuple[Backup, ...]
    skipped_store_error: tuple[Backup, ...]
    skipped_busy: tuple[Backup, ...]
    communities: Mapping[ServerId, CommunityId]


@dataclass(frozen=True)
class DeleteDanglingBackups:
    """List, and with ``apply`` delete, backup rows whose archive is gone.

    A dangling row is one whose archive HEAD (the store's ``size``) answers NotFound.
    Such a row is listed as a backup but cannot be downloaded or restored. Every row of
    every server (or of ``server_id``'s) is checked, whatever its size.

    Each row is checked under its server's lifecycle lock, taken per row as the
    integrity sweep takes it: a delete holds the lock from its archive removal to its
    row removal, so under it a row is never seen mid-delete. The row is re-read under
    the lock, so one deleted since the listing is passed over. A row whose lock stays
    busy past the wait budget is skipped. Only a NotFound answer is a verdict: a HEAD
    that fails any other way (an outage, a timeout, a 5xx) skips the row, which is never
    deleted on it.

    With ``apply``, each dangling row is deleted in the same hold, once the lock is
    confirmed still held. Only the row is deleted; the store is sent no archive delete.
    A true dangling row has no archive to delete, and a NotFound that was false, from a
    store that flapped, would take the real archive with the row. A false one instead
    leaves the archive in the store with no row: no listing shows it, and the row-less
    archive reclaim deletes it once the grace has passed since a pass first saw it with
    no row, however old the backup is. Each deletion is audited post-commit as
    ``backup:delete_dangling`` with ``actor_id``, ``None`` when run headless, as the
    sweep audits its verdicts.

    Before each deletion, in the same hold, ``ownership`` is asked whether the
    store is still this database's (STORAGE.md Section 4.3). A store that stops
    being it mid-pass, an fs root whose mount drops or a bucket that goes,
    answers NotFound for every later HEAD, whether the archive exists or not.
    A refusal stops the pass with :class:`StoreNotOwnedError`; the rows already
    deleted stay deleted.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    audit: AuditRecorder
    ownership: StoreOwnership
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        apply: bool,
        server_id: ServerId | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> DanglingBackups:
        async with self.uow:
            if server_id is None:
                servers = await self.uow.servers.list_all()
            else:
                found = await self.uow.servers.get_by_id(server_id)
                servers = [] if found is None else [found]
        dangling: list[Backup] = []
        skipped_store_error: list[Backup] = []
        skipped_busy: list[Backup] = []
        for server in servers:
            async with self.uow:
                rows = await self.uow.backups.list_for_server(server.id)
            for listed in rows:
                try:
                    async with self.lifecycle_lock.hold(server.id) as lock:
                        async with self.uow:
                            backup = await self.uow.backups.get_by_id(listed.id)
                        if backup is None:
                            continue
                        try:
                            await self.backup_store.size(
                                community_id=server.community_id,
                                server_id=server.id,
                                storage_ref=backup.storage_ref,
                            )
                        except BackupNotFoundError:
                            pass
                        except Exception:  # noqa: BLE001 - no answer is no verdict
                            _LOG.warning(
                                "dangling backups: backup %s of server %s skipped: "
                                "the store could not say whether its archive "
                                "exists; re-run once the store is healthy",
                                backup.id.value,
                                server.id.value,
                                exc_info=True,
                            )
                            skipped_store_error.append(backup)
                            continue
                        else:
                            continue  # the archive exists
                        dangling.append(backup)
                        if apply:
                            await self._delete(lock, server, backup, actor_id)
                except ServerBusyError:
                    _LOG.info(
                        "dangling backups: backup %s skipped, server %s is busy "
                        "(another lifecycle operation holds it); re-run to "
                        "check it",
                        listed.id.value,
                        server.id.value,
                    )
                    skipped_busy.append(listed)
        return DanglingBackups(
            servers_scanned=len(servers),
            dangling=tuple(dangling),
            skipped_store_error=tuple(skipped_store_error),
            skipped_busy=tuple(skipped_busy),
            communities={server.id: server.community_id for server in servers},
        )

    async def _delete(
        self,
        lock: HeldLifecycleLock,
        server: Server,
        backup: Backup,
        actor_id: uuid.UUID | None,
    ) -> None:
        # A store that stops being this database's mid-pass answers NotFound for
        # every later HEAD, so the marker is checked again before each deletion.
        refusal = await self.ownership.refusal()
        if refusal is not None:
            raise StoreNotOwnedError(refusal)
        # The row only: a NotFound that was false, from a store that flapped, would take
        # the real archive with the row.
        await lock.ensure_held()
        async with self.uow:
            await self.uow.backups.delete(backup.id)
            await self.uow.commit()
        _LOG.info(
            "dangling backups: deleted backup %s of server %s (storage_ref %s), "
            "whose archive the store reports missing",
            backup.id.value,
            server.id.value,
            backup.storage_ref,
        )
        await self.audit.record(
            AuditEvent(
                operation=BACKUP_DELETE_DANGLING,
                outcome=Outcome.SUCCESS,
                actor_id=actor_id,
                community_id=server.community_id.value,
                target_type=TARGET_BACKUP,
                target_id=backup.id.value,
            )
        )


class RetentionPrunes:
    """The retention prunes policy writes start, run in the background.

    One per process, on app state. A policy write starts its prune here once its commit
    is done and answers without waiting for it, since a prune of a long backlog can
    outlive a proxy's timeout. Each prune takes the per-server lifecycle lock as it
    would inline. The prunes of one server are coalesced: the writes made while its
    prune runs mark it to run once more when that one ends, and that prune reads the
    newest policy. They never wait on the lock behind it, where a slow prune would make
    them give up. A prune that fails is logged with its server, and the next successful
    scheduled backup run prunes again. ``aclose`` cancels the prunes still running, at
    shutdown: each one's later deletions are left for the next run.
    """

    def __init__(self) -> None:
        # One task per server that has a prune to run; holding it keeps it
        # from the GC until it ends.
        self._tasks: dict[ServerId, asyncio.Task[None]] = {}
        # The prune each server's task runs next: the newest write's.
        self._pending: dict[ServerId, tuple[PruneScheduledBackups, CommunityId]] = {}

    def start(
        self,
        prune: PruneScheduledBackups,
        *,
        community_id: CommunityId,
        server_id: ServerId,
    ) -> None:
        self._pending[server_id] = (prune, community_id)
        if server_id not in self._tasks:
            self._tasks[server_id] = asyncio.create_task(self._run(server_id))

    async def _run(self, server_id: ServerId) -> None:
        try:
            while (pending := self._pending.pop(server_id, None)) is not None:
                prune, community_id = pending
                try:
                    await prune(community_id=community_id, server_id=server_id)
                except Exception:  # noqa: BLE001 - best-effort: the policy write landed
                    _LOG.exception(
                        "retention prune after policy write failed for server %s",
                        server_id.value,
                    )
        finally:
            # No await since the last pop, so a write that comes after it
            # finds no task and starts one.
            del self._tasks[server_id]

    async def aclose(self) -> None:
        """Cancel the prunes still running and wait for them to end."""

        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@dataclass(frozen=True)
class SetBackupRetention:
    """Set a server's backup retention policy (backup:schedule).

    Validates the policy fields into a :class:`RetentionPolicy`
    (:class:`InvalidRetentionPolicyError` -> 422 at the edge), persists the canonical
    JSON shape on the server row, then starts a prune at once. The prune runs in the
    background (:class:`RetentionPrunes`), so the write answers once its commit is done,
    before the prune ends. The prune is best-effort — the policy write is the operation,
    so a prune failure is logged, not raised; the next successful scheduled backup run
    re-prunes.

    With ``only_if_unset`` the policy is set only while the server has none, checked by
    the write itself. A server that has one raises :class:`RetentionAlreadySetError`
    (409 at the edge): nothing is written and no prune starts.
    """

    uow: UnitOfWork
    prune: PruneScheduledBackups
    prunes: RetentionPrunes

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        keep_last: int | None = None,
        daily: int | None = None,
        weekly: int | None = None,
        monthly: int | None = None,
        only_if_unset: bool = False,
    ) -> RetentionPolicy:
        policy = RetentionPolicy.from_fields(
            keep_last=keep_last, daily=daily, weekly=weekly, monthly=monthly
        )
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
            written = await self.uow.servers.update_backup_retention(
                server_id, policy.to_json(), only_if_unset=only_if_unset
            )
            if only_if_unset and not written:
                raise RetentionAlreadySetError(str(server_id.value))
            await self.uow.commit()
        self.prunes.start(self.prune, community_id=community_id, server_id=server_id)
        return policy


@dataclass(frozen=True)
class ClearBackupRetention:
    """Clear a server's backup retention policy (backup:schedule).

    Writes ``None`` to ``backup_retention``, which the column binds as a JSON null; like
    a SQL NULL it means no policy, so scheduled backups then accumulate unbounded.
    Nothing to prune on clear, and a prune running then stops before its next deletion
    (:class:`PruneScheduledBackups`).
    """

    uow: UnitOfWork

    async def __call__(self, *, community_id: CommunityId, server_id: ServerId) -> None:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
            await self.uow.servers.update_backup_retention(server_id, None)
            await self.uow.commit()


async def _load_backup(
    uow: UnitOfWork,
    community_id: CommunityId,
    server_id: ServerId,
    backup_id: BackupId,
) -> Backup:
    """Load a community-scoped backup, 404ing an unknown or cross-server id."""

    async with uow:
        await load_server(uow, community_id, server_id)
        backup = await uow.backups.get_by_id(backup_id)
        if backup is None or backup.server_id != server_id:
            raise BackupNotFoundError(str(backup_id.value))
        return backup


def download_grant_resource(
    community_id: uuid.UUID, server_id: uuid.UUID, backup_id: uuid.UUID
) -> str:
    """The opaque resource string a backup download grant is bound to.

    Binds the whole triple, so a grant minted for one backup opens neither
    another backup nor the same backup id addressed under a different server or
    community. The identity Port treats this as an opaque string. Takes the raw
    path ids because both the minting route and the redeeming dependency see the
    triple as URL segments.
    """

    return f"backup-download:{community_id}:{server_id}:{backup_id}"


@dataclass(frozen=True)
class DownloadBackup:
    """Stream a backup archive in its native format (backup:read).

    Resolves the (community-scoped) backup, then opens a read stream over the
    stored archive bytes through the :class:`BackupArchiveStore` seam — no
    recompression, the exact stored ``tar.gz`` bytes. An unknown / cross-server
    backup is :class:`BackupNotFoundError` (the edge 404s, no existence signal).

    Size and stream are separate operations (mirroring :class:`DownloadFile`) so the
    edge can resolve a ``Range`` request against the archive's size before it opens
    anything: an unsatisfiable range must be answered without a stream, and a
    satisfiable one opens a *ranged* stream. The size is read from the store, never from
    ``Backup.size_bytes`` — that column is nullable on legacy rows, while the declared
    length must equal the streamed byte count exactly.

    The backup row is resolved ONCE, up front, and carried to both operations:
    :meth:`resolve` loads it while the status is still choosable, and
    :meth:`archive_size` / :meth:`archive_stream` take the loaded row rather than each
    re-reading it. A backup's ``storage_ref`` never changes for the row's lifetime
    (create / upload / restore all leave the archive immutable), and a delete racing the
    download removes the archive BEFORE the row, so it is surfaced by the stream's own
    store miss on its first iteration.

    The exception is ``DeleteServer``: it cascades every backup ROW away while
    deliberately RETAINING the newest archive, so a download of that backup racing it
    has no store miss, and serves a 200 whose body completes at the declared length. A
    404 stays reachable whenever the cascade precedes :meth:`resolve`.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore

    async def resolve(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        backup_id: BackupId,
    ) -> Backup:
        """Load the (community-scoped) backup row once, before any byte is served.

        An unknown / cross-server backup is :class:`BackupNotFoundError` here — the same
        miss the edge 404s — resolved before anything is on the wire. The returned row
        carries the ``storage_ref`` both :meth:`archive_size` and :meth:`archive_stream`
        read, so the download reads the metadata row exactly once.
        """

        return await _load_backup(self.uow, community_id, server_id, backup_id)

    async def archive_size(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        backup: Backup,
    ) -> int:
        """The stored archive's byte count — the whole representation's length."""

        return await self.backup_store.size(
            community_id=community_id,
            server_id=server_id,
            storage_ref=backup.storage_ref,
        )

    def archive_stream(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        backup: Backup,
        byte_range: tuple[int, int] | None = None,
    ) -> AsyncIterator[bytes]:
        """Open the archive's bytes, or the inclusive ``byte_range`` slice of them."""

        return self.backup_store.open(
            community_id=community_id,
            server_id=server_id,
            storage_ref=backup.storage_ref,
            byte_range=byte_range,
        )


@dataclass(frozen=True)
class UploadBackup:
    """Store an off-host backup archive as a new restorable backup.

    The archive is VALIDATED before it is stored: bounded by ``max_bytes``, what the
    backup writers can write (:data:`MAX_BACKUP_UPLOAD_BYTES`;
    :class:`FileTooLargeError` -> 413), and proven to open as a gzip tar whose every
    member is a traversal-safe relative path (:class:`InvalidBackupArchiveError` ->
    422). Only then is it streamed into Storage verbatim (no recompression), its size
    recorded, and a ``source=uploaded`` metadata row committed — so an uploaded backup
    is restorable through the exact same restore flow as a created one.

    That last sentence is exactly why the validation also refuses a member named
    ``server.properties/…`` (:class:`InvalidFilePathError` with
    ``reason="platform_managed_path"`` -> 422): the restore republishes the members
    verbatim as ``current/``, so such a member would stand a directory where the
    platform publishes a file. See :func:`_validate_backup_archive` for why the refusal
    belongs here rather than at restore.

    The validation runs off the event loop thread, on the archive-validation pool it
    shares with the other upload doors (:mod:`.archive_validation`), so a crafted upload
    can hold a thread of that pool but none of the default executor's. The loop still
    runs late while it validates: the validating thread holds the GIL as it
    decompresses.

    ``content`` is the request's spooled upload, which the request owns. The validation
    and then the store each read it from its start a chunk at a time, so the body is
    never held whole in memory.

    Once the body is read, a client that disconnects does not cancel the request: the
    validation runs to its end and the backup is stored. Nor does a shutdown: uvicorn
    keeps its default shutdown timeout, none (``serve.py``), so its graceful shutdown
    waits for the call to end. A cancelled call stops waiting at once and stores
    nothing. The thread cannot be stopped: it runs on to its own end, holding its pool
    thread and the spool, which stays open until it is garbage-collected.

    Empty gzip members and zero padding after the gzip stream add no decompressed bytes,
    so the caps do not see them. The gzip layer bounds what they cost instead: at most
    10,000 gzip members, and zero padding skipped in bulk.

    The caps are fields so a test can inject a tiny cap and trip the guard with a
    small archive; production wiring uses the defaults.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    clock: Clock
    max_bytes: int = MAX_BACKUP_UPLOAD_BYTES
    max_entries: int = MAX_BACKUP_ENTRIES
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        content: BinaryIO,
        created_by: uuid.UUID | None = None,
    ) -> Backup:
        # The checks below are verdicts about the body alone, so they run before
        # the lock and never extend its hold.
        size = size_of(content)
        if size > self.max_bytes:
            raise FileTooLargeError(str(size))
        # Decompression is CPU-bound (see the docstring for what the caps leave
        # unbounded): on the event loop it would stall every other request on the
        # process, and on the default executor a few such uploads would starve
        # everything else that runs there.
        await run_archive_validation(
            _validate_backup_archive,
            content,
            max_entries=self.max_entries,
            max_decompressed_bytes=self.max_decompressed_bytes,
        )

        # Another community's server is not found before the lock.
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
        # Hold the per-server lifecycle lock across the server check, the archive write
        # and the row commit, as CreateBackup does. Without it a DeleteServer landing
        # between the check and the write prunes the server's storage and removes it,
        # and the write then lands an archive no delete saw. The body is already fully
        # received, so the lock never waits on the client's network.
        async with self.lifecycle_lock.hold(server_id) as lock:
            async with self.uow:
                await load_server(self.uow, community_id, server_id)

            # Store the archive BEFORE recording its row, as CreateBackup does. The
            # archive is stored verbatim, so its size is the body's and needs no read
            # back.
            storage_ref = uuid.uuid4().hex
            backup = Backup(
                id=BackupId.new(),
                server_id=server_id,
                storage_ref=storage_ref,
                size_bytes=size,
                source=BackupSource.UPLOADED,
                # An off-host archive bypasses the create-direction integrity gate, so
                # its structural health is unknown until the sweep checks it.
                health=BackupHealth.UNKNOWN,
                created_by=created_by,
                created_at=self.clock.now(),
            )
            # Each guarded write is checked right before it, as in CreateBackup.
            await lock.ensure_held()
            await self.backup_store.store(
                community_id=community_id,
                server_id=server_id,
                stream=read_off_loop(content),
                storage_ref=storage_ref,
            )
            commit_sent = False
            try:
                await lock.ensure_held()
                async with self.uow:
                    # As in CreateBackup: a refused INSERT raises before the
                    # COMMIT is sent.
                    async with self.uow.savepoint():
                        await self.uow.backups.add(backup)
                    commit_sent = True
                    await self.uow.commit()
            except BaseException as exc:
                if commit_sent:
                    _keep_unconfirmed_archive(backup)
                else:
                    await _discard_archive(
                        self.backup_store,
                        community_id=community_id,
                        server_id=server_id,
                        storage_ref=storage_ref,
                        cancelled=isinstance(exc, asyncio.CancelledError),
                    )
                raise
            return backup


@dataclass(frozen=True)
class ServerBackupStatistics:
    """Per-server backup usage: count, bytes, newest/oldest (backup:read).

    Community-scoped (loads the community-checked server first). ``total_bytes``
    sums only the rows whose ``size_bytes`` is recorded; legacy NULL-size rows are
    counted in ``unknown_size_count`` and excluded from the total — an honest
    "unknown" rather than a wrong sum.

    Lazily backfills legacy NULL ``size_bytes`` rows whose archive still exists, so once
    backfilled they join the total rather than staying an honest-but-partial unknown.
    Sharing that probe with the listing means sharing its failure behaviour: a store
    fault fails the read rather than returning a total silently missing the rows the
    store could not size. See :func:`_backfill_null_sizes`.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore

    async def __call__(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> BackupStatistics:
        async with self.uow:
            await load_server(self.uow, community_id, server_id)
            rows = await self.uow.backups.list_for_server(server_id)
        rows = await _backfill_null_sizes(
            self.uow, self.backup_store, community_id, server_id, rows
        )
        return _aggregate(rows)


@dataclass(frozen=True)
class GlobalBackupStatistics:
    """Platform-wide backup usage (platform-admin).

    The smallest honest global shape: total count, summed known bytes, the
    NULL-size (legacy/unknown) count, and the newest/oldest timestamps across the
    whole platform. Gated by the platform-admin axis at the edge, so no community
    scope applies.
    """

    uow: UnitOfWork

    async def __call__(self) -> BackupStatistics:
        async with self.uow:
            return await self.uow.backups.global_statistics()


async def _backfill_null_sizes(
    uow: UnitOfWork,
    backup_store: BackupArchiveStore,
    community_id: CommunityId,
    server_id: ServerId,
    rows: list[Backup],
) -> list[Backup]:
    """Compute + persist ``size_bytes`` for legacy NULL rows whose archive exists.

    The lazy backfill on read, whose two halves the retention prune also runs before it
    ranks. Only NULL-size rows trigger a store call, and the persisted value makes it
    one-time per row. The caller has closed its unit of work: each store call is a HEAD
    that can take as long as the store's timeouts allow, so none runs with a session
    open, which would keep a pool connection checked out for that long. The sizes are
    then written in a short unit of work of their own, opened only when there is one to
    write. The returned ``rows`` carry any computed size so the listing/total reflect it
    immediately.

    **Only a missing archive is tolerated** (``BackupNotFoundError``, a dangling row):
    its NULL size stays and the remaining rows are still backfilled. **Everything else
    propagates and fails the read**: a null size is indistinguishable from a genuinely
    unrecorded one, so nothing in a degraded response would identify it as degraded. The
    cost is accepted knowingly: during an outage the read fails entirely, including the
    rows whose sizes were already recorded.

    **Propagating is not the same as answering 503.** A transient store fault, on either
    backend, is :class:`BackupStorageUnavailableError`, which the edge answers 503. A
    standing one, an ``EACCES`` on fs or a 403 from the object store, reaches the edge
    as a generic 500.
    """

    await _record_sizes(
        uow, await _probe_null_sizes(backup_store, community_id, server_id, rows)
    )
    return rows


async def _probe_null_sizes(
    backup_store: BackupArchiveStore,
    community_id: CommunityId,
    server_id: ServerId,
    rows: list[Backup],
) -> dict[BackupId, int]:
    """HEAD each NULL-size row, set the size on the row, and return the sizes.

    The store half of :func:`_backfill_null_sizes`, run with no unit of work open.
    """

    sizes: dict[BackupId, int] = {}
    for row in rows:
        if row.size_bytes is None:
            try:
                size_bytes = await backup_store.size(
                    community_id=community_id,
                    server_id=server_id,
                    storage_ref=row.storage_ref,
                )
            except BackupNotFoundError:
                continue
            row.size_bytes = sizes[row.id] = size_bytes
    return sizes


async def _record_sizes(uow: UnitOfWork, sizes: dict[BackupId, int]) -> None:
    """Write ``sizes`` in a short unit of work, opened only when there is one.

    The database half of :func:`_backfill_null_sizes`.
    """

    if sizes:
        async with uow:
            for backup_id, size_bytes in sizes.items():
                await uow.backups.update_size(backup_id, size_bytes)
            await uow.commit()


def _aggregate(rows: list[Backup]) -> BackupStatistics:
    known = [b.size_bytes for b in rows if b.size_bytes is not None]
    times = [b.created_at for b in rows]
    return BackupStatistics(
        count=len(rows),
        total_bytes=sum(known),
        unknown_size_count=len(rows) - len(known),
        newest=max(times) if times else None,
        oldest=min(times) if times else None,
    )


def _validate_backup_archive(
    content: BinaryIO,
    *,
    max_entries: int,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> None:
    """Prove the upload is a traversal-safe, bounded gzip tar before storing.

    Backups are self-contained ``tar.gz`` archives (STORAGE.md Section 2). The archive
    must open as a gzip tar, carry at most ``max_entries`` members, and every member
    must pass the member rule restore and the health probe apply
    (:func:`~mc_server_dashboard_api.archive_member.unrestorable_reason`): a regular
    file or directory at a relative, canonical name, with no absolute path, no ``..``,
    no empty or ``.`` segment and no link or special member, and a root
    ``server.properties`` of at most 4 MiB, the most the Worker reads. Each member is
    read the way restore reads it, without the tar root prefix, so a ``./``-prefixed
    archive and its ``./`` root entry are accepted. The rule runs here so an archive
    restore would refuse is refused BEFORE it lands in the store, rather than failing
    later as unreadable. A ``\\`` is an ordinary name character, as restore reads it. An
    archive that names one path both as a file and as a directory, a file member and
    another member at it or below it, in either order, is refused too: no restore can
    hold both. The gate keeps every member's path to find one
    (:class:`~mc_server_dashboard_api.archive_member.MemberPaths`), so its memory grows
    with the member count, up to about 850 MiB at ``max_entries``' 1,000,000.

    ``content`` is read from its start and left open: the store reads it again.

    The compressed body is already capped, but a gzip member can expand ~1000x, so the
    DECOMPRESSED byte count is bounded by ``max_decompressed_bytes``. Every byte
    decompressed counts: the stream is read through
    :class:`~mc_server_dashboard_api.archive_member.CappedReader`, so headers,
    extended-header data, skipped member data, padding and the read past the
    end-of-archive marker count as member data does, and a walk that seeks back, which
    would decompress the stream again, is refused. So is one over the header limits
    restore and the health check hold a backup to (``STORAGE_HEADER_LIMITS``), with the
    limit as the message: more than 1 MiB of headers between two members, since
    ``tarfile`` holds extended-header data whole, or members that hold more than 32 PAX
    records each or 8 Mi characters of names, link names and PAX records plus 16 Ki a
    member, or more than 1,000,000 GNU sparse regions in all. A backup the platform
    writes holds a member for every file, so 8 Mi alone would refuse one of many files.
    ``tarfile`` is opened not to keep the members it hands out (``stream=True``), so the
    allowance costs no memory. So is a member header restore refuses, read through
    ``HeaderCheckedTarInfo`` as restore reads it: a chain of extended headers too long
    for ``tarfile`` to read, a header cut short or with a sparse field that does not
    read as a number, one whose size, sparse map or name cannot describe a file as
    ``tarfile`` reads it, and a sparse map of more than 10,000 regions. Each file
    member's body is drained too, and what it holds counts toward the same cap on its
    own: for a sparse member that includes holes restore writes but nothing
    decompresses. Raises :class:`InvalidBackupArchiveError` (422) on any violation.

    The archive must also read to its end. The tar is walked through
    :class:`EndCheckedReader` over :class:`GzipReader`: the walk must stop at the
    end-of-archive marker, so a header past the first that does not read is refused
    rather than cutting the member list short, and the stream is then read on to the
    gzip end. Only zeros may follow the marker, each gzip member's header, CRC32 and
    ISIZE must check, only another gzip member or zero padding may follow one, and there
    may be at most 10,000 of them.

    Two names carry their own error instead. The archive's member names ARE the restored
    working set's rel paths (:class:`RestoreBackup` republishes the extraction as
    ``current/``), so a member named ``server.properties/…`` would stand a DIRECTORY
    where the platform publishes a file, and one at or under the Worker's
    generation-marker name is the Worker's own. Each is refused HERE, before the archive
    is stored, because the extraction itself lives in Storage below this seam. The
    refusal is :class:`InvalidFilePathError` (422) with
    ``reason="platform_managed_path"`` or ``reason="reserved_name"``, the same answers
    the files-API doors give, rather than an ``invalid_archive`` indistinguishable from
    "not a gzip tar". Only the ROOT names are guarded: a nested
    ``backups/server.properties/…`` member is ordinary user data.
    """

    content.seek(0)
    try:
        with (
            GzipReader(content, close_source=False) as gz,
            tarfile.TarFile(
                fileobj=(
                    stream := EndCheckedReader(
                        CappedReader(gz, max_decompressed_bytes),
                        header_limits=STORAGE_HEADER_LIMITS,
                    )
                ),
                mode="r",
                tarinfo=HeaderCheckedTarInfo,
                stream=True,
            ) as tar,
        ):
            count = 0
            total = 0
            paths = MemberPaths()
            for read in stream.members(tar):
                count += 1
                if count > max_entries:
                    raise InvalidBackupArchiveError("too many entries")
                # Read and judged exactly as restore reads and judges it.
                member = without_tar_root_prefix(read)
                if member is None:
                    continue
                reason = unrestorable_reason(member)
                if reason is not None:
                    raise InvalidBackupArchiveError(
                        f"unsafe member: {_echoed_name(read.name)} {reason}"
                    )
                # A directory member materializes AT its own name; a file member
                # materializes its PARENT on the way.
                _refuse_dir_at_root_properties(
                    member.name
                    if member.isdir()
                    else str(PurePosixPath(member.name).parent)
                )
                # The Worker's generation-marker name, whether the member is that entry
                # or lies under it.
                _refuse_reserved_root_name(member.name)
                # The member-name rule: restore publishes every member as a name of the
                # working set. Not the characters a files-API door refuses: the
                # platform's own backup of names a running server created must upload
                # again.
                name_refusal = member_name_refusal(member.name, is_dir=member.isdir())
                if name_refusal is not None:
                    raise InvalidBackupArchiveError(
                        f"unsafe member: {_echoed_name(read.name)} is refused by "
                        f"the member-name rule ({name_refusal})"
                    )
                paths.add(member.name, is_dir=member.isdir())
                if member.isfile():
                    handle = tar.extractfile(member)
                    if handle is not None:
                        total = _drain_capped(handle, total, max_decompressed_bytes)
            if (collision := paths.collision()) is not None:
                path, below = collision
                raise InvalidBackupArchiveError(
                    f"unsafe member: {_echoed_name(path)} is named both as a file "
                    "and as a directory"
                    + ("" if below is None else f" (above {_echoed_name(below)})")
                )
            for _chunk in stream.read_past_end_marker():
                pass
    except CapExceededError as exc:
        raise InvalidBackupArchiveError("decompressed size exceeds cap") from exc
    except (HeaderLimitError, GzipMemberLimitError) as exc:
        raise InvalidBackupArchiveError(str(exc)) from exc
    except _TAR_GZ_READ_ERRORS as exc:
        # Not ``tarfile.TarError`` alone: a cut or damage inside a member's data
        # surfaces from the gzip layer as ``EOFError`` / ``zlib.error``. A header
        # ``tarfile`` fails on, or one that cannot describe a file as ``tarfile`` reads
        # it, is a ``ReadError`` from ``HeaderCheckedTarInfo``. The tuple guards our own
        # code in the loop too, and none of it raises one of these: the helpers it calls
        # (``without_tar_root_prefix``, ``unrestorable_reason``, ``_echoed_name``, the
        # two ``_refuse_*`` guards, ``member_name_refusal``, ``MemberPaths``,
        # ``_drain_capped``) only slice, split, sort and build ``PurePosixPath`` s, and
        # refuse with ``ServerError`` s, none of which subclasses a member of the tuple.
        # The read past the end-of-archive marker raises them by design: a ``ReadError``
        # for anything but zeros there, and the gzip layer's own errors for its trailer.
        # So does the walk for a seek back; the cap is ``CapExceededError``, not one of
        # them, and a walk over the header limits, or a gzip stream over its member cap,
        # is named above.
        raise InvalidBackupArchiveError("not a gzip tar archive") from exc


def _echoed_name(name: str) -> str:
    """Render an uploaded member name for a refusal message, bounded.

    A name up to :data:`_MAX_ECHOED_NAME_CHARS` renders as its ``repr``; a longer
    one as the ``repr`` of its first that-many characters plus a marker naming the
    original length, so the operator still sees which member it is.
    """

    if len(name) <= _MAX_ECHOED_NAME_CHARS:
        return repr(name)
    return f"{name[:_MAX_ECHOED_NAME_CHARS]!r}…(truncated, {len(name)} chars)"


def _drain_capped(handle: IO[bytes], total: int, max_bytes: int) -> int:
    """Drain a member's body in chunks, bounding the cumulative total.

    Mirrors ``files._read_capped`` but counts only — the validator never needs the
    bytes, just proof the archive stays under the cap. ``total`` is the running sum
    across prior members; the sum is checked after every chunk so a single member aborts
    mid-read rather than materializing first. The ``CappedReader`` beneath already
    bounds what is decompressed; this bounds what a member holds, which for a sparse
    member includes its holes. Returns the updated running total.
    """

    while True:
        chunk = handle.read(_UPLOAD_STREAM_CHUNK)
        if not chunk:
            return total
        total += len(chunk)
        if total > max_bytes:
            raise InvalidBackupArchiveError("decompressed size exceeds cap")
