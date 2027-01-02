"""One-shot check of existing backups and snapshots.

The create and restore integrity gates check an artifact as it is written or
restored. This sweep is the maintenance pass an operator runs to re-check the
artifacts of every server (or of one) and record the result:

- **Backups**: for each backup row, run the read-only ``check_backup_health``
  probe and write the verdict to the ``health`` column: ``HEALTHY`` for a sound
  archive, ``QUARANTINED`` for a structurally corrupt one, ``UNREADABLE`` for one
  whose bytes cannot be read back or are missing. What the probe does is
  backend-specific: the fs adapter extracts the archive under the
  decompressed-byte cap and fscks the region files; the object adapter streams the
  stored archive end to end, proving the store can still produce it, and fscks
  each region file as it walks the archive's members. Every row
  is re-read whatever its current health, so a condemned row whose archive now
  reads back sound returns to ``HEALTHY``.
- **Snapshots** (no DB row): fsck the published ``current`` world in place and
  log and audit its health. This half is fs-only: the object backend materializes
  no working set to walk, so the sweep reports its snapshots as **not examined**
  rather than counting them scanned and clean.

A delete removes the archive before the row, so a row can be visible while its
archive is already gone. The backup half checks each backup under the server's
lifecycle lock, which a delete holds across both removals: the sweep waits out a
delete in flight instead of condemning its archive as missing. The lock is taken
per backup, not per server, so a heavy pass never blocks a start, restore or
backup for more than one archive check; inside it the row is re-read, since it may
have been deleted since the listing. A backup whose lock stays busy past the
lock's wait budget is skipped for this run, with no verdict and no audit, and
counted as ``backups_skipped_busy``; the server's other backups and its snapshot
are still checked. The snapshot half takes no lifecycle lock, since ``current`` is
published by an atomic swap. A publish in the API process can still reclaim the
snapshot under the CLI's walk, since the fsck's reader lease is per process; the
fsck then re-reads ``current`` and walks the snapshot a publish moved it to.

A store that is not this database's answers NotFound for every archive, and so does
one that goes away, as an fs root whose mount drops. So before a missing archive
condemns a backup, ``ownership`` is asked whether the store is still this database's
(STORAGE.md Section 4.3). A refusal stops the pass with :class:`StoreNotOwnedError`;
the verdicts already written stay.

A quarantined backup, an unreadable backup and a flagged snapshot each emit an
audit entry, a backup's once its verdict has committed. The actor is the operator
who ran the sweep (``None`` when run headless). Re-running it is safe: the same
bytes yield the same verdict.
"""

from __future__ import annotations

import enum
import logging
import uuid
from collections import Counter
from dataclasses import dataclass

from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.audit.domain.operations import (
    BACKUP_MARK_UNREADABLE,
    BACKUP_QUARANTINE,
    SNAPSHOT_QUARANTINE,
    TARGET_BACKUP,
    TARGET_SERVER,
)
from mc_server_dashboard_api.audit.domain.recorder import AuditRecorder
from mc_server_dashboard_api.servers.domain.backup import Backup, BackupHealth
from mc_server_dashboard_api.servers.domain.backup_store import (
    BackupArchiveStore,
    SnapshotScan,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    BackupNotFoundError,
    BackupStorageUnavailableError,
    BackupUnreadableError,
    ServerBusyError,
    StoreNotOwnedError,
)
from mc_server_dashboard_api.servers.domain.lifecycle_lock import (
    HeldLifecycleLock,
    LifecycleLock,
    NullLifecycleLock,
)
from mc_server_dashboard_api.servers.domain.store_ownership import StoreOwnership
from mc_server_dashboard_api.servers.domain.unit_of_work import UnitOfWork
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
)

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SweepSummary:
    """Counts emitted by a sweep run (servers, backups, snapshots).

    ``snapshots_scanned`` counts only servers whose ``current`` was published AND
    actually walked (an unpublished server has nothing to fsck and is skipped);
    ``snapshots_flagged`` is how many of those were structurally corrupt.

    ``snapshots_not_examined`` counts servers whose snapshot the backend never
    looked at. On the object backend that is every server, published or not, since
    it reads nothing that would tell the two apart. It is kept out of
    ``snapshots_scanned`` because "scanned: N, flagged: 0" is a verdict.

    ``backups_skipped_busy`` counts backups left unexamined because another
    lifecycle operation held their server's lock past its wait budget; they got no
    verdict, and re-running the sweep checks them.

    The three condemned-backup counts are kept apart because an operator acts on
    them differently: ``backups_quarantined`` is a structurally corrupt world
    (``QUARANTINED``, still force-restorable), ``backups_unreadable`` is an archive
    the store cannot produce or a restore may not take, and ``backups_dangling`` is
    a row with no archive at all. The last two both write ``UNREADABLE``, but a
    missing object and a damaged one point at different storage faults.
    """

    servers_scanned: int
    backups_healthy: int
    backups_quarantined: int
    backups_unreadable: int
    backups_dangling: int
    backups_skipped_busy: int
    snapshots_scanned: int
    snapshots_flagged: int
    snapshots_not_examined: int


class _BackupOutcome(enum.Enum):
    """What the sweep did with one backup row; tallied into the summary."""

    HEALTHY = enum.auto()
    QUARANTINED = enum.auto()
    UNREADABLE = enum.auto()
    DANGLING = enum.auto()
    SKIPPED_BUSY = enum.auto()


@dataclass(frozen=True)
class IntegritySweep:
    """Re-check existing backups and snapshots (see the module docstring).

    Covers all servers, or one when ``server_id`` is passed. ``actor_id``
    attributes the audit entries to the operator who ran the command.
    """

    uow: UnitOfWork
    backup_store: BackupArchiveStore
    audit: AuditRecorder
    ownership: StoreOwnership
    lifecycle_lock: LifecycleLock = NullLifecycleLock()

    async def __call__(
        self, *, server_id: ServerId | None = None, actor_id: uuid.UUID | None = None
    ) -> SweepSummary:
        servers = await self._servers_to_scan(server_id)
        backups = Counter[_BackupOutcome]()
        snapshots_scanned = 0
        snapshots_flagged = 0
        snapshots_not_examined = 0
        for server in servers:
            _LOG.info("integrity sweep: scanning server %s", server.id.value)
            backups.update(await self._sweep_backups(server, actor_id))
            scanned, flagged, not_examined = await self._sweep_snapshot(
                server, actor_id
            )
            snapshots_scanned += scanned
            snapshots_flagged += flagged
            snapshots_not_examined += not_examined
        summary = SweepSummary(
            servers_scanned=len(servers),
            backups_healthy=backups[_BackupOutcome.HEALTHY],
            backups_quarantined=backups[_BackupOutcome.QUARANTINED],
            backups_unreadable=backups[_BackupOutcome.UNREADABLE],
            backups_dangling=backups[_BackupOutcome.DANGLING],
            backups_skipped_busy=backups[_BackupOutcome.SKIPPED_BUSY],
            snapshots_scanned=snapshots_scanned,
            snapshots_flagged=snapshots_flagged,
            snapshots_not_examined=snapshots_not_examined,
        )
        _LOG.info(
            "integrity sweep done: %d servers, %d backups healthy, %d quarantined "
            "(corrupt world), %d unreadable (archive bytes unproducible), "
            "%d dangling, %d skipped busy, %d snapshots scanned, %d flagged, "
            "%d not examined (backend walks no snapshot at rest)",
            summary.servers_scanned,
            summary.backups_healthy,
            summary.backups_quarantined,
            summary.backups_unreadable,
            summary.backups_dangling,
            summary.backups_skipped_busy,
            summary.snapshots_scanned,
            summary.snapshots_flagged,
            summary.snapshots_not_examined,
        )
        return summary

    async def _servers_to_scan(self, server_id: ServerId | None) -> list[Server]:
        async with self.uow:
            if server_id is None:
                return await self.uow.servers.list_all()
            server = await self.uow.servers.get_by_id(server_id)
            return [server] if server is not None else []

    async def _sweep_backups(
        self, server: Server, actor_id: uuid.UUID | None
    ) -> Counter[_BackupOutcome]:
        async with self.uow:
            backups = await self.uow.backups.list_for_server(server.id)
        outcomes = Counter[_BackupOutcome]()
        for listed in backups:
            # Per backup rather than per server, so the lock is never held across
            # more than one archive check.
            try:
                async with self.lifecycle_lock.hold(server.id) as lock:
                    # Re-read under the lock: the row may have been deleted (or
                    # re-judged) since the listing.
                    async with self.uow:
                        backup = await self.uow.backups.get_by_id(listed.id)
                    if backup is None:
                        _LOG.info(
                            "integrity sweep: backup %s was deleted during the "
                            "sweep; nothing to check",
                            listed.id.value,
                        )
                        continue
                    outcomes[
                        await self._check_backup(lock, server, backup, actor_id)
                    ] += 1
            except ServerBusyError:
                # Another lifecycle operation (a backup being deleted, a restore,
                # ...) held the server past the lock's wait budget; this row may be
                # mid-delete, so no verdict is safe now. Skip it rather than fail
                # the pass; a re-run checks it.
                _LOG.info(
                    "integrity sweep: backup %s skipped, server %s is busy (another "
                    "lifecycle operation holds it); re-run the sweep to check it",
                    listed.id.value,
                    server.id.value,
                )
                outcomes[_BackupOutcome.SKIPPED_BUSY] += 1
        return outcomes

    async def _check_backup(
        self,
        lock: HeldLifecycleLock,
        server: Server,
        backup: Backup,
        actor_id: uuid.UUID | None,
    ) -> _BackupOutcome:
        """Probe one backup's archive and persist (and audit) its verdict.

        A verdict is written only while ``lock`` still holds: a lock
        lost during the probe may have let a delete of this backup begin.
        """

        try:
            corrupt_count = await self.backup_store.check_backup_health(
                community_id=server.community_id,
                server_id=server.id,
                storage_ref=backup.storage_ref,
            )
        except BackupNotFoundError:
            refusal = await self.ownership.refusal()
            if refusal is not None:
                raise StoreNotOwnedError(refusal) from None
            # No archive at all: nothing to restore, override or not, so it
            # gets the same verdict as bytes the store cannot produce. Each
            # verdict line is logged once its verdict is written.
            await self._condemn(lock, server, backup, BackupHealth.UNREADABLE, actor_id)
            _LOG.warning(
                "integrity sweep: backup %s has no archive (dangling row); "
                "marking unreadable",
                backup.id.value,
            )
            return _BackupOutcome.DANGLING
        except BackupUnreadableError as exc:
            # The archive exists but the store cannot produce its bytes, or they
            # hold nothing a restore may take: a member the store will not
            # extract, or more than the decompressed-size cap. UNREADABLE, not
            # QUARANTINED: neither can be force-restored the way a corrupt world
            # can. The store's own words say which.
            await self._condemn(lock, server, backup, BackupHealth.UNREADABLE, actor_id)
            _LOG.warning(
                "integrity sweep: backup %s archive cannot be restored (%s); "
                "marking unreadable",
                backup.id.value,
                exc.why,
            )
            return _BackupOutcome.UNREADABLE
        except BackupStorageUnavailableError:
            # An outage is no verdict about this archive. Stop, naming the row the
            # pass died on so the operator knows where it ended; the CLI turns this
            # into a clean failure rather than a traceback. ``exc_info`` matters:
            # the storage error hides the client error that names the actual fault,
            # which survives only in the ``__cause__`` chain.
            _LOG.error(
                "integrity sweep: aborting at backup %s on server %s — the "
                "object store could not serve the archive read. No verdict was "
                "written for it; re-run the sweep once the store is healthy.",
                backup.id.value,
                server.id.value,
                exc_info=True,
            )
            raise
        health = BackupHealth.QUARANTINED if corrupt_count else BackupHealth.HEALTHY
        if health is BackupHealth.QUARANTINED:
            await self._condemn(lock, server, backup, health, actor_id)
            outcome = _BackupOutcome.QUARANTINED
        else:
            await lock.ensure_held()
            async with self.uow:
                await self.uow.backups.update_health(backup.id, health)
                await self.uow.commit()
            outcome = _BackupOutcome.HEALTHY
        # Logged once written, so a sweep that stops at a lost lock leaves no
        # line for a verdict it did not write.
        _LOG.info(
            "integrity sweep: backup %s -> %s (%d corrupt region files)",
            backup.id.value,
            health.value,
            corrupt_count,
        )
        return outcome

    async def _condemn(
        self,
        lock: HeldLifecycleLock,
        server: Server,
        backup: Backup,
        health: BackupHealth,
        actor_id: uuid.UUID | None,
    ) -> None:
        """Persist a QUARANTINED / UNREADABLE verdict on a backup row and audit it.

        Every condemned backup goes through this one write, so the verdict and its
        audit entry cannot drift apart. The audit operation follows the verdict.
        """

        await lock.ensure_held()
        async with self.uow:
            await self.uow.backups.update_health(backup.id, health)
            await self.uow.commit()
        operation = (
            BACKUP_MARK_UNREADABLE
            if health is BackupHealth.UNREADABLE
            else BACKUP_QUARANTINE
        )
        await self._audit_backup_verdict(
            server.community_id, backup, operation, actor_id
        )

    async def _sweep_snapshot(
        self, server: Server, actor_id: uuid.UUID | None
    ) -> tuple[int, int, int]:
        """Fsck one server's published snapshot -> (scanned, flagged, not examined)."""

        outcome = await self.backup_store.check_current_health(
            community_id=server.community_id, server_id=server.id
        )
        if outcome is SnapshotScan.NOT_PUBLISHED:
            return 0, 0, 0  # no published snapshot: nothing to fsck.
        if outcome is SnapshotScan.NOT_EXAMINED:
            # Say so rather than log a "healthy" verdict nothing established.
            _LOG.info(
                "integrity sweep: snapshot for server %s not examined (this storage "
                "backend does not fsck published snapshots at rest)",
                server.id.value,
            )
            return 0, 0, 1
        if outcome == 0:
            _LOG.info(
                "integrity sweep: snapshot for server %s healthy", server.id.value
            )
            return 1, 0, 0
        _LOG.warning(
            "integrity sweep: snapshot for server %s corrupt (%d region files)",
            server.id.value,
            outcome,
        )
        await self._audit_snapshot_flag(server, actor_id)
        return 1, 1, 0

    async def _audit_backup_verdict(
        self,
        community_id: CommunityId,
        backup: Backup,
        operation: str,
        actor_id: uuid.UUID | None,
    ) -> None:
        await self.audit.record(
            AuditEvent(
                operation=operation,
                outcome=Outcome.SUCCESS,
                actor_id=actor_id,
                community_id=community_id.value,
                target_type=TARGET_BACKUP,
                target_id=backup.id.value,
            )
        )

    async def _audit_snapshot_flag(
        self, server: Server, actor_id: uuid.UUID | None
    ) -> None:
        # Snapshots are filesystem-only (no DB id), so the audit targets the server
        # whose published ``current`` was found corrupt.
        await self.audit.record(
            AuditEvent(
                operation=SNAPSHOT_QUARANTINE,
                outcome=Outcome.SUCCESS,
                actor_id=actor_id,
                community_id=server.community_id.value,
                target_type=TARGET_SERVER,
                target_id=server.id.value,
            )
        )
