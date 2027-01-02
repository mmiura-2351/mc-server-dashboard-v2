"""Reference-counted garbage collection of the content-addressed JAR pool.

Reclaim pooled JARs no longer referenced by any live server row.

**Reference model.** A pooled JAR (content-addressed by its SHA-256) is LIVE iff
some server row's config records it as its resolved JAR
(``resolved_jar_sha256``) — the bounded scan the :class:`LiveJarReferences` seam
returns. The model rests on three facts:

- The hydrate endpoint splices that exact pooled JAR into the working-set tar at
  transfer time (dataplane/api/transfers.py), keyed off the row's resolved key.
- Snapshots and backups do NOT pin pool JARs: the Worker's snapshot packs the
  ``server.jar`` a prior hydrate unpacked into the working dir (worker datatransfer
  ``packTar``), and a start after a restore pools the JAR again if it is gone.
- Deleting a server removes its row, and with it that server's reference (the
  config key).

Everything else in the pool — a JAR present but referenced by no row — is an
orphan to reclaim.

**Safety window.** ``StartServer`` ensures (downloads + stores) the resolved JAR
into the pool BEFORE it commits the server row carrying that JAR's key
(servers/application/lifecycle.py: ``_ensure_jar`` runs first, the
``config[resolved_jar_sha256]`` write + ``commit`` come after placement). So
there is a window where a freshly-pooled JAR is present but not yet referenced by
any committed row — exactly an orphan to this GC. Deleting it would race an
in-flight start. A pass therefore lists the pool once, at its start, and spares
each JAR whose store/upload time in that listing is less than
:data:`GC_SAFETY_WINDOW` old; the window only has to exceed the put-to-commit gap
of a normal start, and one hour is comfortably beyond it while keeping reclaim
timely. A JAR first pooled after the listing is not in the pass. One the listing
shows older than the window is judged by that time even when a start pools it
again during the pass: on fs and remote-fs the put replaces the file, restarting
its time after the listing read it, and on the object backend the put skips the
upload, so the time does not change. Such a JAR is kept only when its row has
committed by the time the pass re-checks the live references, immediately before
its delete. Otherwise it is deleted, even under a start that has not committed its
row yet.

**Ownership.** The reference model holds only if the pool's store belongs to this
database: on a store another database also uses, that database's JARs are
referenced by no row here. Each pass therefore asks the store's owner marker first
and raises :class:`StoreNotOwnedError` unless it names this installation (STORAGE.md
Section 4.3).

**Record and failures.** Each reclaimed JAR is logged at INFO with its key, size and
age, and each pass ends with one summary line, at DEBUG when the pass neither
reclaimed nor failed anything. A JAR whose delete fails is logged at WARNING and
skipped, and the pass goes on: one JAR that keeps failing must not starve every JAR
after it. Five failed deletes in a row end the pass, and its summary
is then at WARNING with the reason (``gc_pass``). A store that gives
no answer at all (:class:`JarPoolUnreachableError`) ends the pass at once, as does a
cancellation; neither logs a summary. A pass that ends early, on a delete that got
no answer or at the fifth failed delete in a row, leaves the JAR it ended at in the
GC's :class:`ResumePoint`. The next pass walks the JARs in key order starting after
it, so failures tied in fact to those JARs cannot starve the JARs after them.
A pass that walks every JAR without ending early clears it, and a
pass without one starts at a random place in key order and walks up or down from
it at random.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from mc_server_dashboard_api.gc_pass import (
    MAX_CONSECUTIVE_FAILED_DELETES,
    STOPPED_AFTER_CONSECUTIVE_FAILURES,
    ResumePoint,
)
from mc_server_dashboard_api.versions.domain.clock import Clock
from mc_server_dashboard_api.versions.domain.errors import (
    JarPoolUnreachableError,
    StoreNotOwnedError,
)
from mc_server_dashboard_api.versions.domain.jar_pool import JarPool
from mc_server_dashboard_api.versions.domain.jar_references import LiveJarReferences
from mc_server_dashboard_api.versions.domain.store_ownership import StoreOwnership

_LOG = logging.getLogger(__name__)

# A pass spares a JAR its listing shows stored less than this long ago (see the
# module docstring for what that leaves out). It must exceed the window in which
# StartServer has put a JAR into the pool but not yet committed the server row
# that references it (ensure-then-commit ordering, lifecycle.py); an unreferenced
# but still-young JAR may be that in-flight start, not a true orphan. One hour is
# comfortably beyond a normal start's put-to-commit gap.
GC_SAFETY_WINDOW = dt.timedelta(hours=1)


@dataclass(frozen=True)
class JarGcResult:
    """What a GC pass scanned and reclaimed (the manual endpoint's response).

    ``scanned`` is the number of JARs listed, ``deleted`` the orphans reclaimed,
    ``freed_bytes`` their combined on-store size, and ``failed`` the orphans whose
    delete failed and were skipped.
    """

    scanned: int
    deleted: int
    freed_bytes: int
    failed: int


@dataclass(frozen=True)
class RunJarPoolGc:
    """Sweep the JAR pool: delete unreferenced, old-enough JARs."""

    pool: JarPool
    references: LiveJarReferences
    clock: Clock
    ownership: StoreOwnership
    resume_point: ResumePoint

    async def __call__(self) -> JarGcResult:
        refusal = await self.ownership.refusal()
        if refusal is not None:
            raise StoreNotOwnedError(f"jar-pool GC refused: {refusal}")
        started = self.clock.now()
        entries = await self.pool.list_entries()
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
                "jar-pool GC pass starts after jar %s, where the last pass ended early",
                self.resume_point.key,
            )
        for entry in self.resume_point.order(entries, lambda e: e.sha256):
            if entry.sha256 in live:
                continue
            if entry.modified_at > cutoff:
                # Inside the safety window: may be an in-flight start's just-pooled
                # JAR whose server row has not committed yet. Spare it.
                continue
            # Re-check live references immediately before delete:
            # on the object backend a re-put of an already-pooled JAR skips the
            # upload, so ``ensure_jar`` re-pooling a JAR does not refresh its
            # store time and the safety window alone cannot protect it. Between
            # the snapshot above and this point, a start may have committed the
            # row referencing it — re-checking avoids reclaiming a live JAR. It
            # stays outside the ``try`` below: a re-read that fails is not a
            # failed delete, and it ends the pass.
            fresh_live = await self.references.live()
            if entry.sha256 in fresh_live:
                continue
            try:
                await self.pool.delete(entry.sha256)
            except JarPoolUnreachableError:
                # Likely not this JAR but the store: every later delete would fail the
                # same way, so the pass ends here. If it is this JAR after all, the next
                # pass starts after it.
                self.resume_point.key = entry.sha256
                raise
            except Exception as exc:  # noqa: BLE001 - one JAR must not end the pass
                failed += 1
                failed_in_a_row += 1
                _LOG.warning(
                    "jar-pool GC could not delete jar %s, skipped it: %s: %s",
                    entry.sha256,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                if failed_in_a_row >= MAX_CONSECUTIVE_FAILED_DELETES:
                    # Likely the store rather than these JARs: stop paying each
                    # later one its retries and a WARNING. The next
                    # pass starts after this one, in case they are these JARs
                    # after all.
                    self.resume_point.key = entry.sha256
                    stopped = True
                    break
                continue
            failed_in_a_row = 0
            deleted += 1
            freed_bytes += entry.size_bytes
            _LOG.info(
                "jar-pool GC reclaimed jar %s (%d bytes, stored %s ago): no server "
                "references it",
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
            "jar-pool GC pass: %d jar(s) listed, %d reclaimed (%d bytes), %d failed, "
            "in %.1fs",
            len(entries),
            deleted,
            freed_bytes,
            failed,
            (self.clock.now() - started).total_seconds(),
            extra={"reason": STOPPED_AFTER_CONSECUTIVE_FAILURES} if stopped else None,
        )
        return JarGcResult(
            scanned=len(entries),
            deleted=deleted,
            freed_bytes=freed_bytes,
            failed=failed,
        )
