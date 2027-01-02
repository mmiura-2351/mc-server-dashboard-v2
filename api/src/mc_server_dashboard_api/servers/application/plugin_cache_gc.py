"""Garbage collection of the content-addressed plugin cache.

Reclaims cached plugin and mod jars that no ``server_plugin`` row references. The
JAR-pool GC (``versions``) and the resource-pack GC have the same structure and
safety model, except that they do not re-read an object's store time before its
delete.

**Reference model.** A cached blob, keyed by its SHA-256, is live iff some
``server_plugin`` row records it as its ``sha256``. Several rows may name one
blob.

**Safety window.** An install caches the jar before it commits the
``server_plugin`` row, and in between the blob looks like an orphan. A pass lists
the blobs once, at its start, and spares each one whose store time is less than
:data:`GC_SAFETY_WINDOW` old; one hour is far more than a normal install needs. A
blob first stored after the listing is not in the pass. Immediately before it
deletes a blob, the pass re-reads the references and then the blob's store time,
and keeps the blob if a row now names it or if it was stored again within the
window. A producer that writes a cached blob again (``rewrite``) restarts its
store time, so a pass that re-reads the time after that write keeps the blob. An
install that reuses a cached blob without writing it again leaves the time old:
its blob is kept only when its row has committed by the re-read of the references,
and otherwise it is deleted, even under an install that has not committed its row
yet.

A write that lands between the pass's re-read of the store time and its delete
is lost with the blob. A backup restore, a side change to ``client`` and a
modpack creation write a blob they reuse again, and once the row naming it has
committed they check that the cache still holds it and store it again if it
does not.

**Ownership.** The reference model holds only if the bucket belongs to this
database: in a bucket another database also uses, that database's blobs are named
by no row here. Each pass therefore asks the bucket's owner marker first and is
refused, with an ERROR, unless it names this installation (STORAGE.md Section 4.3).

**Record and failures.** Each reclaimed blob is logged at INFO with its key, size
and age, and each pass ends with one summary line, at DEBUG when the pass neither
reclaimed nor failed anything. A blob whose delete fails is logged at WARNING and
skipped, and the pass goes on. Five failed deletes in a row end the pass, and its
summary is then at WARNING with the reason. A store that gives no answer at all
(:class:`PluginCacheStorageUnreachableError`) ends the pass at once, as does a
cancellation; neither logs a summary. After a pass that ended early on a failed
delete, the next one starts after the blob it ended at, so blobs that always fail
cannot starve the ones after them (``gc_pass.py``).
"""

from __future__ import annotations

import abc
import datetime as dt
import logging
from dataclasses import dataclass

from mc_server_dashboard_api.gc_pass import (
    MAX_CONSECUTIVE_FAILED_DELETES,
    STOPPED_AFTER_CONSECUTIVE_FAILURES,
    ResumePoint,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.errors import (
    PluginCacheStorageUnreachableError,
)
from mc_server_dashboard_api.servers.domain.plugin_cache_store import (
    PluginCacheStore,
)
from mc_server_dashboard_api.servers.domain.store_ownership import StoreOwnership

_LOG = logging.getLogger(__name__)

# A pass spares a blob stored less than this long ago, by its listing or by the re-read
# before its delete. See module docstring.
GC_SAFETY_WINDOW = dt.timedelta(hours=1)


@dataclass(frozen=True)
class PluginCacheGcResult:
    """What a GC pass scanned and reclaimed.

    ``scanned`` is the number of blobs listed, ``deleted`` the orphans reclaimed,
    ``freed_bytes`` their combined on-store size, and ``failed`` the orphans whose
    delete failed and were skipped.
    """

    scanned: int
    deleted: int
    freed_bytes: int
    failed: int


class LivePluginCacheReferences(abc.ABC):
    """Port: the set of cached-blob content keys live plugin rows reference."""

    @abc.abstractmethod
    async def live(self) -> set[str]:
        """Return every distinct ``sha256`` referenced by a ``server_plugin`` row."""


@dataclass(frozen=True)
class RunPluginCacheGc:
    """Sweep the plugin cache: delete unreferenced, old-enough blobs."""

    cache: PluginCacheStore
    references: LivePluginCacheReferences
    clock: Clock
    ownership: StoreOwnership
    resume_point: ResumePoint

    async def __call__(self) -> PluginCacheGcResult:
        refusal = await self.ownership.refusal()
        if refusal is not None:
            _LOG.error("plugin-cache GC refused: %s", refusal)
            return PluginCacheGcResult(scanned=0, deleted=0, freed_bytes=0, failed=0)
        started = self.clock.now()
        entries = await self.cache.list_entries()
        live = await self.references.live()
        now = self.clock.now()
        cutoff = now - GC_SAFETY_WINDOW
        deleted = 0
        freed_bytes = 0
        failed = 0
        failed_in_a_row = 0
        stopped = False
        if self.resume_point.key is not None:
            _LOG.debug(
                "plugin-cache GC pass starts after blob %s, where the last pass "
                "ended early",
                self.resume_point.key,
            )
        for entry in self.resume_point.order(entries, lambda e: e.sha256):
            if entry.sha256 in live:
                continue
            if entry.modified_at > cutoff:
                continue
            # Re-read the references and then the blob's store time immediately
            # before the delete: a row may have committed since the reads above, and
            # a producer that reuses a cached blob writes it again before it commits
            # its row, which restarts that time. Both stay outside the ``try``
            # below: a re-read that fails is not a failed delete, and it ends the
            # pass.
            fresh_live = await self.references.live()
            if entry.sha256 in fresh_live:
                continue
            fresh = await self.cache.entry(entry.sha256)
            if fresh is None or fresh.modified_at > cutoff:
                continue
            try:
                await self.cache.delete(entry.sha256)
            except PluginCacheStorageUnreachableError:
                # Not this blob but the store: every later delete would fail the
                # same way, so the pass ends here. If it is this blob after all,
                # the next pass starts after it.
                self.resume_point.key = entry.sha256
                raise
            except Exception as exc:  # noqa: BLE001 - one blob must not end the pass
                failed += 1
                failed_in_a_row += 1
                _LOG.warning(
                    "plugin-cache GC could not delete blob %s, skipped it: %s: %s",
                    entry.sha256,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                if failed_in_a_row >= MAX_CONSECUTIVE_FAILED_DELETES:
                    # Likely the store rather than these blobs: stop paying each
                    # later one its retries and a WARNING. The next
                    # pass starts after this one, in case they are these blobs
                    # after all.
                    self.resume_point.key = entry.sha256
                    stopped = True
                    break
                continue
            failed_in_a_row = 0
            deleted += 1
            freed_bytes += entry.size_bytes
            _LOG.info(
                "plugin-cache GC reclaimed blob %s (%d bytes, stored %s ago): no "
                "plugin row names it",
                entry.sha256,
                entry.size_bytes,
                now - entry.modified_at,
            )
        if not stopped:
            # The pass came round without ending early.
            self.resume_point.key = None
        level = logging.INFO if deleted or failed else logging.DEBUG
        _LOG.log(
            logging.WARNING if stopped else level,
            "plugin-cache GC pass: %d blob(s) listed, %d reclaimed (%d bytes), "
            "%d failed, in %.1fs",
            len(entries),
            deleted,
            freed_bytes,
            failed,
            (self.clock.now() - started).total_seconds(),
            extra={"reason": STOPPED_AFTER_CONSECUTIVE_FAILURES} if stopped else None,
        )
        return PluginCacheGcResult(
            scanned=len(entries),
            deleted=deleted,
            freed_bytes=freed_bytes,
            failed=failed,
        )
