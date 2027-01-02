"""The ``Storage`` Port (docs/app/STORAGE.md Section 3).

The API-side authoritative store for world data, server JARs, and backups
(FR-DATA-1). It is the only component that touches the pluggable backend; callers
depend on this Port and the wiring binds a config-selected adapter (fs / remote-fs
/ object) with no change to any use case (FR-DATA-2).

The contract is split into five cohesive Port interfaces along the requirement
areas of Section 3 — working-set hydrate/snapshot, JAR store/reuse, backup
archives, authoritative-copy file edits, and file version retention — and
:class:`Storage` composes all five. A use case may depend on the narrow slice it
needs; the wiring binds one adapter that satisfies the whole contract.

Every operation is scoped by an explicit ``(community_id, server_id)`` (JARs are
unscoped), so the adapter resolves the namespace and enforces isolation; no
operation accepts an absolute path. Reads expose byte streams (``AsyncIterator``)
and writes accept them, so the data plane streams through without full
buffering. The wire transport across the API<->Worker boundary is *not* part of
this Port (Sections 3.1 and 9.3); Storage only guarantees the
authoritative-side semantics.
"""

from __future__ import annotations

import abc
import contextlib
import datetime as dt
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import BinaryIO

from mc_server_dashboard_api.storage.domain.value_objects import (
    BackupKey,
    CommunityId,
    FileVersion,
    GenerationStamp,
    JarKey,
    RelPath,
    ServerId,
    VersionId,
    VersionOrigin,
)
from mc_server_dashboard_api.storage.integrity.region import WorkingSetReport

# A byte stream: async so an adapter can read/transfer without buffering the whole
# working set or JAR in memory (STORAGE.md Sections 3.1, 3.2).
ByteStream = AsyncIterator[bytes]

# The caller's check, run under the per-server publish lock, that the snapshot's
# publisher may still publish. ``False`` refuses the commit.
PublisherFence = Callable[[], Awaitable[bool]]

# The caller's check, run under the per-server lock immediately before a restore
# or a prune first writes to the live working set, that the caller still holds
# the exclusion it started under. It refuses by raising: the error
# propagates unchanged and nothing past the check is written.
ExclusionFence = Callable[[], Awaitable[None]]

# The caller's check of the root ``server.properties`` a restore staged, given
# its bytes, or ``None`` when the staging holds no such file. It
# refuses by raising: the error propagates unchanged and nothing is published.
PropertiesCheck = Callable[[bytes | None], Awaitable[None]]


class HydrateSource:
    """AsyncIterator[bytes] over the working-set tar with an atomic generation.

    ``generation`` is ``None`` until the first chunk is pulled; after that it
    carries the marker value read atomically with the snapshot lease.
    This coupling eliminates the race between a standalone ``current_generation``
    read and the deferred lease acquisition that ``open_hydrate_source`` performs on
    first iteration.

    Structurally satisfies ``ByteStream`` (``AsyncIterator[bytes]``).
    """

    def __init__(self, inner: AsyncIterator[bytes]) -> None:
        self._inner = inner
        self.generation: int | None = None

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        return await self._inner.__anext__()

    async def aclose(self) -> None:
        aclose = getattr(self._inner, "aclose", None)
        if aclose is not None:
            await aclose()


class SearchView(abc.ABC):
    """What a file search reads of a working set (:meth:`FileStore.open_search_view`).

    Each method answers, and raises, as the store's method of its name.
    """

    @abc.abstractmethod
    async def list_dir(self, rel_path: RelPath) -> list[DirEntry]: ...

    @abc.abstractmethod
    async def read_file(self, rel_path: RelPath) -> bytes: ...


class WorkingSetView(abc.ABC):
    """Read-only view pinned to one snapshot via an active-reader lease.

    Used by export/download to ensure the entire walk reads from a single
    consistent snapshot even when a concurrent restore/publish flips
    ``current/`` mid-stream. The view is an async context
    manager: ``__aenter__`` acquires the lease and ``__aexit__`` releases it.
    """

    @abc.abstractmethod
    async def list_dir(self, rel_path: RelPath) -> list[DirEntry]:
        """List a directory in the pinned snapshot.

        Returns ``[]`` for the root of an unpublished server. Raises
        :class:`~.errors.NotFoundError` for a missing subdirectory. The pin holds
        the snapshot as a whole, not the subtrees in it, so a ``delete_dir`` of a
        pinned directory races the listing and must surface as that same miss.
        Entries are described exactly as :meth:`FileStore.list_dir`
        describes them: one deleted while the listing is taken is omitted,
        and every other one describes itself rather than what it points at.
        The set of paths that miss is the same too, and so is the
        set it refuses — a symlink at any component.
        """

    @abc.abstractmethod
    def open_file_stream(self, rel_path: RelPath) -> ByteStream:
        """Open a chunked read stream over one file in the pinned snapshot.

        Raises :class:`~.errors.NotFoundError` if the file is absent. The pin
        holds the snapshot as a whole, not the individual files in it, so a delete
        of one pinned file races the read and must surface as that same miss;
        because locating the file is part of opening it, that race
        can only be reported on the stream's FIRST iteration. What the view can
        settle without touching the file — an unpinned (unpublished) view, and a
        path with a symlink at any component — is raised when
        the stream is constructed instead. Callers therefore have to be ready for
        the outcome at either point; every caller in the tree reaches it through a
        generator, so both arrive at the same place.

        The stream's first iteration has to happen inside the view: the stream
        takes a lease of its own then, and only the view's lease keeps the snapshot
        from being reclaimed until it does. A stream first iterated after the view
        exits may raise :class:`~.errors.NotFoundError`. A stream already started
        may outlive the view, and keeps its snapshot leased until it finishes or
        is closed.

        The set of paths that miss is exactly :meth:`FileStore.open_file_stream`'s,
        and so is the set it refuses, or the export walk would read bytes the view's
        own listing did not describe.
        """

    @abc.abstractmethod
    async def pruned(self) -> bool:
        """Whether a delete has pruned the server's working set.

        The lease holds the pinned snapshot against a publish, a restore and the
        sweep, but not against :meth:`Storage.prune_to_final_snapshot`, which removes
        it while a walk may still be reading it. Each file it removed reads as the
        miss of a file deleted on its own, so a walk cannot tell from its reads that
        it lost the rest. A prune that finds the ``current`` pointer advances the
        generation, then removes the pointer, and only then any file. So asked after
        a walk's last read, a pointer still there means the prune removed nothing.
        No pointer under a generation above 0 is the prune, which may have removed
        files the walk missed. It is also a first publish caught between its
        generation bump and its pointer, which leaves a view opened before it
        nothing to read. A server that was never published, with no pointer at
        generation 0, is not pruned.
        """

    @abc.abstractmethod
    async def __aenter__(self) -> WorkingSetView: ...

    @abc.abstractmethod
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None: ...


# The publisher id recorded for an API-initiated restore, an authoritative publish
# with no producing Worker. The bump it makes, like a snapshot commit's, has the
# commit refuse an upload already in flight. Recording a sentinel (rather than
# ``None``) makes a later publish on an older base one from a different publisher,
# which the publish-time guard (STORAGE.md Section 8) refuses unless its Worker is
# the assigned one and does not await a hydrate.
RESTORE_PUBLISHER = "api-restore"

# The publisher id recorded for an API-initiated authoritative file edit:
# ``write_file`` / ``delete_file`` / ``delete_dir`` / ``make_dir`` /
# ``rename_file`` / ``rename_dir`` / ``rollback_file`` mutate ``current/`` in place.
# The bump has a scratch with held == store hydrate rather than boot the PRE-edit
# world, and has the commit refuse an upload already in flight. The sentinel puts a
# later publish from that scratch under the guard's rule above, which would
# otherwise let it through as the same publisher's. A distinct sentinel from
# RESTORE_PUBLISHER (the guard treats them identically) tells an operator an
# edit-bumped generation from a restore-bumped one.
API_EDIT_PUBLISHER = "api-edit"


@dataclass(frozen=True)
class DirEntry:
    """One entry in a ``current/`` directory listing (STORAGE.md Section 3.4)."""

    name: str
    is_dir: bool
    size: int


@dataclass(frozen=True)
class SubtreeExtent:
    """How deep and how long a ``current/`` directory's subtree is.

    ``depth`` is the deepest directory level below the directory, which is level
    0 itself: a child directory is level 1, and a directory holding none is 0.
    ``longest`` is the longest path below it, relative to it, in bytes: a child
    ``a`` is 1 and ``a/b`` is 3, and an empty directory is 0. Both are measured
    on the names as stored, whatever characters they hold, and no deeper than
    the measure was asked to go: a subtree that reaches that depth reports it as
    its ``depth``, and its names past it are not measured.
    """

    depth: int
    longest: int


@dataclass(frozen=True)
class JarPoolStats:
    """Aggregate stats for the content-addressed JAR pool.

    ``count`` is the number of pooled JARs and ``total_bytes`` their combined
    on-store size. Platform-admin operational visibility only — there is no GC
    here.
    """

    count: int
    total_bytes: int


@dataclass(frozen=True)
class JarPoolEntry:
    """One pooled JAR's identity, size, and modification time.

    The unit the reference-counted GC scans: ``key`` is the content address,
    ``size_bytes`` the on-store size (the freed-bytes accounting), and
    ``modified_at`` the store/upload time the GC's safety window reads (a pass
    spares each JAR whose time in its one listing is less than the window old).
    ``modified_at`` is timezone-aware UTC.
    """

    key: JarKey
    size_bytes: int
    modified_at: dt.datetime


@dataclass(frozen=True)
class BackupEntry:
    """One stored backup archive's key and store time.

    ``modified_at`` is when the store last wrote the archive, timezone-aware UTC:
    the file's mtime on fs, the object's ``LastModified`` on the object backend.
    The row-less archive reclaim ages a deleted server's archives by it; a live
    server's it ages from when a pass first saw them with no row.
    """

    key: BackupKey
    modified_at: dt.datetime


@dataclass(frozen=True)
class KeptBackup:
    """The backup archive ``DeleteServer`` kept under a server.

    ``key`` is ``None`` when the server had no backup archive to keep.
    """

    key: BackupKey | None


@dataclass(frozen=True)
class StoredServer:
    """One server the store holds data for, and its kept-backup record.

    ``kept`` is ``None`` when the server holds no record that reads: a server
    never deleted, or one deleted before ``DeleteServer`` wrote the record.
    """

    community_id: CommunityId
    server_id: ServerId
    kept: KeptBackup | None


class SnapshotHandle(abc.ABC):
    """An opaque handle to an in-flight incoming snapshot transfer.

    Returned by :meth:`WorkingSetStore.begin_snapshot`; identifies the isolated
    ``incoming/<transfer-id>/`` staging area the bytes land in until publish. The
    adapter owns its representation; callers only pass it back to ``write_snapshot``
    / ``commit_snapshot`` / ``abort_snapshot``.
    """


class WorkingSetStore(abc.ABC):
    """Port slice: working-set hydrate egress + snapshot ingest.

    See STORAGE.md Section 3.1.
    """

    @abc.abstractmethod
    def open_hydrate_source(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        *,
        exclude: frozenset[str] = frozenset(),
    ) -> HydrateSource:
        """Open a read stream over the current authoritative working set.

        The data plane reads from this to feed a Worker on start/relocation
        (hydrate). Reads ``current/``. Raises :class:`~.errors.NotFoundError` if no
        snapshot has been published for the server.

        ``exclude`` names exact top-level member relpaths to omit from the stream.
        When the resolved JAR is being injected, the caller passes
        ``frozenset({"server.jar"})`` so the working set's embedded (stale) copy
        does not reach the Worker beside the freshly injected one: its unpack
        refuses a name it has already written, so the hydrate would fail.

        The returned :class:`HydrateSource` exposes ``generation`` — ``None`` until
        the first chunk is pulled, then the marker value read atomically with the
        snapshot lease. The endpoint stamps this on the response header
        instead of a separate ``current_generation`` call, closing the race where a
        bump between the two mislabels the served bytes.

        POSIX semantics reliance: on fs/remote-fs the stream reads the snapshot
        directory ``current`` resolved to *at open time*. A concurrent publish flips
        ``current`` to a new snapshot and only then reclaims the superseded one, so a
        hydrate already reading the old snapshot keeps reading complete bytes (the
        directory it holds open is not unlinked out from under it).
        """

    @abc.abstractmethod
    async def begin_snapshot(
        self, community_id: CommunityId, server_id: ServerId
    ) -> SnapshotHandle:
        """Start an incoming snapshot transfer (allocate ``incoming/<id>/`` staging)."""

    @abc.abstractmethod
    async def write_snapshot(
        self,
        handle: SnapshotHandle,
        stream: ByteStream,
        *,
        expected_base: int | None = None,
    ) -> None:
        """Stream the Worker's working set into staging only — never ``current/``.

        May be called incrementally; each chunk lands under the handle's staging
        area. ``current/`` is untouched until :meth:`commit_snapshot`.

        ``expected_base`` is the base the caller will pass to :meth:`commit_snapshot`.
        Staging that a concurrent delete's prune removed while it was being written
        is refused with :class:`~.errors.PrunedStoreError`, which
        consumes the handle.
        """

    @abc.abstractmethod
    async def commit_snapshot(
        self,
        handle: SnapshotHandle,
        *,
        publisher: str | None = None,
        expected_base: int | None = None,
        publisher_fence: PublisherFence | None = None,
        declared_base: int | None = None,
    ) -> int:
        """Atomically publish the staged snapshot, returning the new generation.

        Atomic publish (STORAGE.md Section 4): move staging into a fresh
        ``snapshots/<id>/``, flip the ``current`` symlink atomically, fsync the
        parent, then reclaim the superseded snapshot. After return, ``current/``
        reflects the staged set or the prior copy, never a mix of the two. It cannot
        tell whether the transfer was complete: the snapshot endpoint's byte count is
        that gate. Refuses a missing or empty staging area with
        :class:`~.errors.IncompleteTransferError`, except that staging a concurrent
        delete's prune removed, before the commit or during its lock-free steps, is
        refused with :class:`~.errors.PrunedStoreError`.

        Bumps and returns the per-server working-set GENERATION: a
        monotonically increasing counter the adapter persists alongside the server's
        snapshots, incremented on each successful publish. The caller hands it to
        the Worker over the data plane as the ``X-Working-Set-Generation`` response
        header, so a start can skip the hydrate of a Worker that already holds the
        store's generation. That decision reads the generation from Storage
        (:meth:`settled_stamp`), not from a DB column. The bump is written under the
        publish's lock immediately
        before the flip, so a publish that fails after it never
        leaves the new ``current/`` at the old generation; one whose flip fails
        leaves the prior ``current/`` one generation ahead. Refused publishes
        (integrity gate, incomplete transfer) do NOT bump.

        ``publisher`` records the id of the Worker producing this snapshot alongside
        the generation, read back via :meth:`current_publisher`.
        The publish-time generation guard uses it to allow a same-Worker re-publish
        whose base lags the store by a lost response (self-heal) while still refusing
        a DIFFERENT Worker's stale-scratch publish (A->B->A). ``None`` (a publish
        that names no Worker) records no publisher; the guard cannot then prove a
        later publisher foreign, so it refuses no stale base on that ground.

        ``declared_base`` is the base generation the publisher declared, the
        generation its scratch was at when it packed. It is recorded
        in the same marker, read back via :meth:`settled_stamp`, so a start can
        tell that the Worker it places holds the lineage ``current`` was published
        from even when that Worker never learnt the generation it minted. ``None``
        records no base. Every other write of the marker (a restore, an at-rest
        edit, a prune) drops it.

        ``expected_base`` closes the upload-window clobber the pre-stream guard
        cannot. The data-plane publish guard evaluates the
        base-generation claim ONCE, before the (multi-minute) upload stream; another
        publish, a restore, an at-rest edit or a prune can advance the store AFTER the
        guard passed. ``expected_base`` is the authoritative generation it observed
        (what ``current`` was at guard time); the commit re-reads the generation
        under the same per-server serialization the bump uses and raises
        :class:`~.errors.StaleGenerationError` when it advanced past
        ``expected_base`` — the staging is discarded and ``current`` keeps the newer
        copy (no bump), so the Worker re-bases on its next start. The data plane
        passes it whether or not the Worker declared a base. ``None`` skips the
        re-check.

        ``publisher_fence`` is awaited once under the same per-server lock,
        immediately before the publish: the caller's pre-commit
        fence ran before the commit's slow steps (the staging fsync, the object
        copy), and the caller's view can change while they stall. ``False``
        refuses with :class:`~.errors.PublisherFencedError`; the staging is
        discarded and nothing is bumped, like the other refusals. The fence runs
        while the lock is held, so it must not wait on anything that can wait on
        this server's lock. ``None`` skips it.

        The content-integrity gate uses the single region rule set: a
        non-4096-aligned tail is the normal on-disk shape of a 26.x world, not a tear,
        on every source — running OR stopped: a sweep-stop timeout, SIGKILL, OOM, or
        crash leaves a stopped world unpadded too, and refusing it would lose the
        stop-leg checkpoint, the last chance to capture the world. The byte-precise
        check still catches realistic tears (a referenced
        chunk overrunning EOF, an entry past EOF, a severed prefix). See the STORAGE.md
        Section 8 region-rule note.
        """

    @abc.abstractmethod
    async def abort_snapshot(self, handle: SnapshotHandle) -> None:
        """Discard an incomplete/failed transfer (delete the staging area).

        ``current/`` is untouched. Idempotent: a second abort, or an abort of an
        already-swept handle, is a no-op (the crash-recovery cleanup path,
        Section 4.3).
        """

    @abc.abstractmethod
    async def current_generation(
        self, community_id: CommunityId, server_id: ServerId
    ) -> int:
        """Return the current authoritative working-set generation.

        The counter :meth:`commit_snapshot` bumps, read back so the hydrate data
        plane can stamp the generation it serves onto the transfer. A server with no
        generation marker yet is generation 0; a prune writes one even for a server
        that never published. 0 is the same value the
        Worker records for an empty/never-hydrated working set, so the reconciler's
        ``worker-gen < store-gen`` comparison treats "nothing published" and "nothing
        held" consistently.
        """

    @abc.abstractmethod
    async def settled_generation(
        self, community_id: CommunityId, server_id: ServerId
    ) -> int:
        """Return the generation once no publish of the server is in progress.

        :meth:`current_generation`, read under the per-server lock that
        :meth:`commit_snapshot` holds from its ``publisher_fence`` to its bump, so
        it waits for a publish that has passed its fence. A caller that has
        committed a state the fence refuses — another Worker assigned — before
        this read sees every publish the fence let through. A publish whose fence
        has not run yet is refused. The skip-hydrate decision reads the
        generation this way, and so does the snapshot upload guard: every
        mutation of the published working set runs whole under
        this lock, so the read never observes one half done.
        """

    @abc.abstractmethod
    async def settled_stamp(
        self, community_id: CommunityId, server_id: ServerId
    ) -> GenerationStamp:
        """Return the whole generation marker, read as :meth:`settled_generation`.

        The generation, the publisher, the base the publisher declared and the
        snapshot a commit wrote the marker for, from one read of the marker under
        the per-server lock. A server with no published snapshot reads generation
        0 with none of them. Under the same lock, ``flipped`` tells whether
        ``current`` is that snapshot: a commit writes the marker before it flips
        ``current``, so a flip that failed leaves the marker naming its Worker
        over the world from before, and ``flipped`` false.
        """

    @abc.abstractmethod
    async def current_publisher(
        self, community_id: CommunityId, server_id: ServerId
    ) -> str | None:
        """Return the publisher the generation marker records.

        The id the latest write of the marker recorded: a :meth:`commit_snapshot`
        records its Worker, and a restore or an at-rest edit an API sentinel. That
        Worker published ``current`` unless its commit's flip failed after the bump,
        which leaves the marker naming it while ``current`` still
        holds the world from before. Read back by the publish-time generation
        guard so it can distinguish a same-Worker re-publish (lost-response
        self-heal) from a different-Worker stale-scratch publish (A->B->A).
        ``None`` when nothing is published, or when the last write recorded no
        publisher (a publish that named no Worker, or a prune) — in which case the
        guard cannot prove a foreign publisher and refuses no stale base on that
        ground.
        """

    @abc.abstractmethod
    async def check_current_health(
        self, community_id: CommunityId, server_id: ServerId
    ) -> WorkingSetReport | None:
        """Structurally fsck the on-disk authoritative snapshot.

        The one-shot sweep's per-snapshot probe: walk ``current/`` for corrupt
        ``.mca`` region files. The implementation holds a reader lease
        for the duration of the walk so a concurrent publish in the same process
        cannot reclaim the snapshot mid-scan. The lease is per
        process, so a publish in another process can, as the API's can under the
        integrity-sweep CLI's walk: the walk then re-reads ``current`` and walks
        it again if a publish moved it. Read-only — it never mutates
        ``current``. Raises :class:`~.errors.NotFoundError` if no snapshot has been
        published, or if ``current`` is gone once the walk ends.

        ``None`` means the backend **examined nothing**: it is the
        answer of an adapter that has no local working set to walk (the object
        backend, STORAGE.md Section 7.3), and is deliberately NOT a healthy report —
        the sweep must be able to tell "nothing was looked at" from "looked at and
        clean". A backend answering ``None`` answers it for every server, published
        or not, since it reads nothing to tell the two apart; the NotFoundError
        clause above is therefore the contract of an adapter that does examine.
        """

    @abc.abstractmethod
    async def prune_to_final_snapshot(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        *,
        fence: ExclusionFence | None = None,
    ) -> None:
        """Collapse a server's working set to one retained final-state archive.

        The DeleteServer reclaim path: pack the current authoritative working set
        (``current/``) into a single self-contained ``tar.gz`` retained at the
        server root, then remove everything else under the server prefix that is not
        a backup archive — the unpacked working-set tree (``snapshots/``,
        ``incoming/``, ``versions/``) and the ``current`` pointer. ``backups/`` is
        left untouched — the caller prunes archives (keep newest, delete the rest)
        through its own seam. After return, the server's only non-backup artifacts
        are the final tar.gz, which carries no DB row, and the generation marker.

        The generation is ADVANCED, never removed or lowered, and the
        advance is durable before the pointer goes: the caller commits its row delete
        only after this prune, so a failed commit leaves a live row whose next
        publish must mint a generation above anything a Worker may still hold. A
        moved generation with no pointer is also how a late commit recognises the
        prune (:class:`~.errors.PrunedStoreError`). The publisher claim is kept until
        the pointer is gone, then cleared: a pointer that survives a failed prune
        still keeps the publish-time guard refusing a stale different-publisher
        upload.

        Packing is mandatory and fail-closed: if the pack fails the working-set tree
        is left intact and the error propagates, so a failed delete never silently
        loses the latest stored state. A server with no published snapshot has
        nothing to pack, but its generation is still advanced, so a racing first
        upload fails its commit re-check like any other; a retry advances it again.
        The retained tar.gz uses the same codec as a backup archive (Section 2), so
        an operator can re-import it.

        Crash-retry safety: the pointer (object) / ``current`` symlink (fs) — the one
        marker that says the working set is still live and re-packable — is
        invalidated the instant the final tar.gz is durable, before any other GC. A
        retried delete that finds no pointer treats the working-set prune as already
        done: it finishes the GC but never re-packs, so it cannot overwrite the good
        final tar.gz with an empty/partial pack from a half-deleted source.

        Unlike :meth:`BackupStore.create_backup_from_current`, the final pack does
        NOT gate on the ``.mca`` integrity check: a corrupt server must still be
        deletable, so a structurally torn region is packed as-is rather than blocking
        the reclaim.

        ``fence`` is awaited once under the per-server lock, after the final tar.gz
        is durable and before the generation advance; with nothing
        published, before the GC. An error it raises propagates with nothing
        removed or advanced, so the store is left as by a prune that failed after
        its pack. It runs while the lock is held, so it must not wait on anything
        that can wait on this server's lock. ``None`` skips it.
        """


class JarStore(abc.ABC):
    """Port slice: content-addressed JAR store/reuse (STORAGE.md Section 3.2)."""

    @abc.abstractmethod
    async def put_jar(self, stream: ByteStream) -> JarKey:
        """Store a JAR, returning its content key (its SHA-256).

        Idempotent: storing identical bytes yields the same key and no duplicate.

        Whether a re-put refreshes the entry's ``modified_at`` is adapter-specific
        and consumers must not rely on it; the JAR-pool GC's live-reference
        re-check immediately before each delete is the defense.
        """

    @abc.abstractmethod
    async def has_jar(self, key: JarKey) -> bool:
        """Test presence so a fetch from an external source can be skipped."""

    @abc.abstractmethod
    def open_jar(self, key: JarKey) -> ByteStream:
        """Read a stored JAR. Raises :class:`~.errors.NotFoundError` if absent.

        The miss surfaces on the stream's FIRST iteration: locating the JAR is
        part of opening it, so a delete racing the open is the same miss as an
        unknown key and never a backend-native error.
        """

    @abc.abstractmethod
    async def jar_pool_stats(self) -> JarPoolStats:
        """Count + total bytes of the pooled JARs.

        A bounded scan of the one content-addressed JAR namespace (Section 3.2) —
        no per-server scope. Operational visibility for a platform admin; this is
        not a GC and does not reference-count.
        """

    @abc.abstractmethod
    async def list_jars(self) -> list[JarPoolEntry]:
        """Enumerate the pooled JARs with key, size, and modification time.

        A bounded scan of the one content-addressed ``jars/`` namespace, the input
        the reference-counted GC diffs against the live reference set. Each
        entry's ``modified_at`` feeds the GC safety window. Sibling of
        :meth:`jar_pool_stats`, which only aggregates the same scan.
        """

    @abc.abstractmethod
    async def delete_jar(self, key: JarKey) -> None:
        """Remove a pooled JAR. Idempotent (no error if absent, like delete_backup).

        The reclaim primitive the GC calls on an unreferenced JAR. Storage
        only deletes the bytes; the reference decision is the GC's.
        """


class BackupStore(abc.ABC):
    """Port slice: backup archive create/list/restore/delete.

    See STORAGE.md Section 3.3.
    """

    @abc.abstractmethod
    async def create_backup_from_current(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey | None = None,
    ) -> BackupKey:
        """Archive the authoritative ``current/`` into ``backups/`` (FR-BAK-1).

        The stopped-server path: Storage only ever archives the authoritative copy
        (Section 3.3). When *key* is provided the archive is stored under that key
        (the caller pre-generates it to record the metadata row once the archive
        exists); when ``None`` a fresh key is minted internally.
        Raises :class:`~.errors.NotFoundError` if nothing is published, and
        :class:`~.errors.ArchiveTooLargeError`, with no backup written, if the
        archive's decompressed stream would be past the decompressed-size cap
        restore holds it to, or the archive would hold more members
        than the backup upload gate's entry cap.
        """

    @abc.abstractmethod
    async def list_backups(
        self, community_id: CommunityId, server_id: ServerId
    ) -> list[BackupKey]:
        """Enumerate a server's backup keys (metadata lives in the DB)."""

    @abc.abstractmethod
    async def list_backup_entries(
        self, community_id: CommunityId, server_id: ServerId
    ) -> list[BackupEntry]:
        """Enumerate a server's backup archives with their store times.

        The archives :meth:`list_backups` lists, each with the time the
        row-less archive reclaim ages a deleted server's archive by.
        """

    @abc.abstractmethod
    async def record_kept_backup(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey | None
    ) -> None:
        """Record which archive ``DeleteServer`` keeps under the server.

        Writes the ``kept-backup.json`` record at the server root in one atomic
        step, replacing any earlier one, so a retried delete records its own
        choice. ``None`` records that it keeps no archive.
        """

    @abc.abstractmethod
    async def list_stored_servers(self) -> list[StoredServer]:
        """Enumerate every server the store holds data for, with its record.

        The row-less archive reclaim reads the record of each server with no row
        to tell the archive its delete kept from one that landed after it. A
        record that does not read as one, and a name that is not a server id, are
        left out of what it says: the record reads as absent, the name is skipped.
        """

    @abc.abstractmethod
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
        """Atomically republish a backup into ``current/`` (FR-BAK-4).

        Atomic publish (Section 4): stage the extracted archive, run the
        restore-direction integrity gate over it, then flip. A backup
        uploaded from elsewhere may carry structurally
        corrupt ``.mca`` region files; by default (``force=False``) a corrupt
        staging is refused with :class:`~.errors.IntegrityCheckError` (carrying the
        report) and ``current`` is left untouched (last-known-good). With
        ``force=True`` the operator override publishes the corrupt working set
        anyway (better a deliberate corrupt restore than none). The
        missing-region gate does not apply: a backup is a complete set
        that legitimately holds fewer regions than the world it replaces.

        Returns the :class:`~...integrity.region.WorkingSetReport` of the extracted
        working set either way (healthy on a clean restore, non-healthy on a forced
        corrupt one) so the caller can quarantine + audit. The application enforces
        the stop precondition; Storage enforces atomicity and stays DB-free. Raises
        :class:`~.errors.NotFoundError` for an unknown key, and
        :class:`~.errors.ArchiveUnreadableError` — ``force`` or not, ``current``
        untouched — when the archive's bytes do not read back as a ``tar.gz``
        (truncated, or damaged gzip / tar framing), and when the
        archive holds a member the extraction refuses: an unsafe path or a root
        ``server.properties`` past 4 MiB, or a link or special member, on both
        backends. An
        archive inflating past the decompressed-size cap raises
        :class:`~.errors.ArchiveTooLargeError`, ``force`` or not.

        The generation is bumped before the flip, so a failure
        before the flip leaves the prior working set live at the advanced
        generation. Holders of the old generation then hydrate it again, which
        displaces and loses a stopped Worker's never-published scratch progress
        on its next start: the accepted cost. A failure after the flip — the
        restored working set live — raises
        :class:`~.errors.RestorePartiallyPublishedError` carrying the report, and
        one that cannot be confirmed either way
        :class:`~.errors.RestorePublicationUnknownError`.

        ``fence`` is awaited once under the per-server lock, after the lock-free
        extraction and copy and before the generation bump. An error
        it raises propagates with nothing bumped or published, and the staged
        copy is left to the cleanup a failed restore gets. It runs while the lock
        is held, so it must not wait on anything that can wait on this server's
        lock. ``None`` skips it.

        ``check_properties`` is awaited once, without the lock, after the
        extraction and the integrity gate and before the copy and the fence, with
        the bytes of the staged root ``server.properties`` file, at most 4 MiB by
        the member rule, or ``None`` when the staging holds none.
        The caller judges the file it will rewrite once the restore has
        published. An error it raises propagates as ``fence``'s does, with
        nothing bumped or published. ``None`` skips it.
        """

    @abc.abstractmethod
    async def check_backup_health(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> WorkingSetReport:
        """Check a stored backup archive (the one-shot sweep's per-backup probe).

        Read-only — it never publishes and never touches ``current`` — so the caller
        persists the verdict (HEALTHY/QUARANTINED) in the DB. Re-running yields the
        same report. Raises :class:`~.errors.NotFoundError` for an unknown key.

        How it is checked is backend-specific:

        - The **fs** adapter extracts the archive into throwaway staging under the
          decompressed-byte cap (the restore extractor), walks it for corrupt
          ``.mca`` region files, discards the staging, and reports the
          findings in the returned :class:`~...integrity.region.WorkingSetReport`.
          An archive that does not extract — truncated, damaged gzip / tar
          framing, or holding a member the extraction refuses —
          raises :class:`~.errors.ArchiveUnreadableError`.
        - The **object** adapter streams the stored object end to end and proves the
          store can still *produce* the archive — the precondition
          restore depends on, which a ``HEAD`` alone never tested — then walks its
          members as restore does, without staging them. It reads each ``.mca``
          member whole, checks it by the same region rules, and reports the
          findings as fs does. An archive the store cannot
          reproduce, or holding a member restore refuses, raises
          :class:`~.errors.ArchiveUnreadableError`, and a backend outage during the
          read raises :class:`~.errors.ObjectStoreUnavailableError` (no verdict
          about the archive).

        On both backends an archive inflating past the decompressed-size cap
        raises :class:`~.errors.ArchiveTooLargeError`, as restore does.
        """

    @abc.abstractmethod
    async def delete_backup(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> None:
        """Remove a backup archive. Idempotent."""

    @abc.abstractmethod
    def open_backup(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey,
        *,
        byte_range: tuple[int, int] | None = None,
    ) -> ByteStream:
        """Open a read stream over a stored backup archive in its native format.

        Streams the archive bytes verbatim (the adapter-internal ``tar.gz`` codec,
        Section 2) with **no** recompression so a download is the exact stored
        bytes; the edge sets the content-type/disposition. Raises
        :class:`~.errors.NotFoundError` for an unknown key, on the stream's FIRST
        iteration: locating the archive is part of opening it, so a delete racing
        the open is the same miss and never a backend-native error.

        ``byte_range`` is an INCLUSIVE ``(first, last)`` byte-position pair,
        already resolved against :meth:`backup_size` by the caller: the stream
        then yields exactly ``last - first + 1`` bytes, which is what an
        interrupted download resumes with. It is a real ranged
        read on the backend (an object-store ranged GET, a filesystem seek), not
        a prefix discarded off the full stream — a multi-GB archive must not be
        re-read to serve its tail.
        """

    @abc.abstractmethod
    async def put_backup(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        stream: ByteStream,
        key: BackupKey | None = None,
    ) -> BackupKey:
        """Store an uploaded backup archive verbatim, returning its key.

        The caller (the upload use case) has already VALIDATED the archive opens and
        its entries are traversal-safe; Storage stores the bytes under the provided
        *key* (when the caller pre-generated it) or a fresh
        ``BackupKey`` in the server's ``backups/``, so the new backup is restorable
        through :meth:`restore_backup` exactly like a created one.
        """

    @abc.abstractmethod
    async def backup_size(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> int:
        """Return a stored backup archive's size in bytes.

        The on-disk archive byte count, recorded as ``size_bytes`` at create/upload.
        Raises :class:`~.errors.NotFoundError` for an unknown key — and for a key
        deleted while the size was being taken, since locating the archive is part
        of measuring it.
        """


class FileStore(abc.ABC):
    """Port slice: authoritative-copy file read/edit for stopped servers.

    See Section 3.4.

    **One resolve rule for every operation here** (Section 6):
    containment is decided first — a ``rel_path`` that leaves the server root is
    :class:`~.errors.PathTraversalError` — and then a path that resolves through a
    SYMLINK at any component is :class:`~.errors.SymlinkRefusedError` rather than
    followed. Symlinks in a working set are unsupported outright, at rest included:
    one can only get there out of band (an operator over SSH), the Worker's
    running-server path already refuses at every component, and hydrate will not
    start a server whose set contains one. On a backend without symlinks (object
    storage, Section 7.3) the second rule is vacuous.

    The MUTATIONS apply the rule to their parent chain, and a symlink DIRENT (a
    leaf link) supports exactly two operations — being listed (as the link,
    :meth:`list_dir`) and being deleted (:meth:`delete_file` unlinks the dirent).
    Every other operation on a leaf link refuses: :meth:`write_file`,
    :meth:`rename_file` / :meth:`rename_dir` with the link as source, and
    :meth:`make_dir` raise :class:`~.errors.SymlinkRefusedError`; :meth:`delete_dir`
    reports :class:`~.errors.NotFoundError` (a link is never a directory dirent
    under lstat, matching the listing's ``is_dir=False``); and
    :meth:`FileVersionStore.retain_file_version` is a no-op. This makes the mutation
    surface match the listing — the delete button acts on the dirent the browser
    shows, and nothing writes through, moves, or destroys a link's target.

    **One mutation errno vocabulary too**. ``RelPath`` bounds neither
    component nor total length, so a name the backend cannot hold reaches every
    mutation from an ordinary client request. Each mutation answers such a name the
    same way as its siblings, so the file browser gets one answer whichever mutation
    it drove:

    - an over-long **source** (:meth:`delete_file`, :meth:`delete_dir`, and the
      ``from_path`` of a rename) is a **miss** — :class:`~.errors.NotFoundError`,
      exactly as a read of the same name is (a name that long can hold nothing);
    - an over-long **destination** or intermediate component (:meth:`write_file`,
      :meth:`make_dir`, and the ``to_path`` of a rename) is a client error, not a
      miss — the name the caller GAVE cannot be created — surfaced as
      :class:`~.errors.NameTooLongError` (the seam's 422);
    - a non-directory already occupying the target, or a component the mutation must
      descend through as a directory, is :class:`~.errors.PathOccupiedError` (the
      seam's 409), the same never-clobber conflict a rename onto an existing
      destination returns. So is a directory at the ``to_path`` of
      :meth:`rename_file`, and any entry at the ``to_path`` of
      :meth:`rename_dir`.

    The over-long name is an **fs / remote-fs realization** (Section 7.3): object
    storage keys carry no ``NAME_MAX``, so the object backend never raises
    :class:`~.errors.NameTooLongError`, the same way the symlink refusal above is
    vacuous there. :class:`~.errors.PathOccupiedError` is raised by both: a name is
    a file or a directory, never both. Object storage has no real directories (a
    directory is only the shared key-prefix of its files), so the object backend
    checks for itself what fs gets from the kernel: a file key at a component the
    mutation needs as a directory, and a prefix at a
    :meth:`rename_file` or :meth:`rename_dir` destination.

    **Every mutation bumps the generation first**: once its
    refusals have passed, and before it changes ``current/``. A refusal leaves the
    store as it was. A failure after the bump may have applied the mutation, in
    part or in whole, and whatever it left live is live at the advanced
    generation, so a Worker holding the old one hydrates instead of booting a
    stale copy. A failure that changed nothing may still have advanced it: holders
    then hydrate the same world again.
    """

    @abc.abstractmethod
    async def read_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        """Read one file from ``current/``. Raises :class:`~.errors.NotFoundError`.

        Whole-bytes by design: this is the small-edit / preview read (and the
        plain ``GET ?path=`` base64 route, where the bytes *are* the JSON
        payload). A large single-file *download* must use
        :meth:`open_file_stream` instead so it does not buffer the whole file in
        RAM.

        With ``max_bytes``, a file larger than that is
        :class:`~.errors.FileTooLargeToReadError`, judged from the size the
        backend reports for it before any byte of it is read. A
        backend that learns the size apart from the bytes also counts the bytes,
        so no read returns more than ``max_bytes``. A missing file is still the
        miss.

        The miss is exactly :meth:`open_file_stream`'s, including a delete racing
        the read: the two must answer the same path the same way or
        the ``?path=`` read and the download of the same file disagree.
        """

    @abc.abstractmethod
    def open_file_stream(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> ByteStream:
        """Open a chunked read stream over one file in ``current/``.

        The per-file analogue of :meth:`open_hydrate_source`: a large single-file
        download streams through without buffering the whole file in memory. The
        contract matches the hydrate stream exactly — the live snapshot is
        resolved and the active-reader lease taken on the FIRST iteration (so a
        stream that is opened but never consumed never pins a snapshot), and the
        lease is released exactly once when the stream finishes, is closed early,
        or raises (Section 4.3). Raises
        :class:`~.errors.NotFoundError` if the file (or any published snapshot) is
        absent, on the stream's FIRST iteration.

        The miss covers every path that names no readable file — gone, a
        directory, reached through one, a symlink that loops, or a
        component longer than the backend can name — and locating
        the file is part of opening it, so a delete racing the open is the same
        miss as an unknown path and never a backend-native error.
        The lease holds the snapshot DIRECTORY, not the files in it, so that race
        is real. A path that names a file the backend cannot read — no
        permission, an I/O error — is NOT a miss and surfaces as itself.

        A path with a symlink at ANY component is not part of that miss: it is
        :class:`~.errors.SymlinkRefusedError`. A read never
        follows a link, because :meth:`list_dir` describes that entry as the link
        and a following read would return bytes the listed size does not account
        for — the size a caller has already put on the wire as a
        ``Content-Length``, and the size a content search gates its per-file
        memory cap on. The rule is per COMPONENT, not per leaf, as the Worker's
        is, so ``?path=alias/inner`` answers the same at rest and while running.
        A working set has no legitimate symlink
        in it anyway (uploads refuse symlink members, the Worker's snapshot tar
        skips them, hydrate rejects them), so symlinks in a working set are
        unsupported outright, at rest included.

        A link that escapes the server root is still the traversal refusal, never
        this one: containment is decided first. A LOOP and an over-long component
        stay inside the miss above — no resolve can name them, so nothing is
        followed and there is nothing to refuse.
        """

    @abc.abstractmethod
    async def list_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> list[DirEntry]:
        """Browse a directory in ``current/``. Raises :class:`~.errors.NotFoundError`.

        Pass ``RelPath(".")`` to list the working-set root itself.

        One miss covers every path that lists nothing: gone, a plain file, reached
        through one, or over-long. Listing the directory is what
        locates it, so a ``delete_dir`` racing the listing is that same miss rather
        than a backend-native error — the lease holds the snapshot directory, not
        the subtrees inside it.

        A listing describes the directory as of a moment, so an ENTRY that is GONE
        when the backend describes it is simply OMITTED — never an error, and never
        a row with a made-up size. An entry that is still there and
        that the backend then fails to describe — no permission, an I/O error — is
        not omitted and surfaces as itself. The directory going away is still the
        miss above, not an empty listing.

        Every entry describes ITSELF, never what it points at. On a
        backend with symlinks that means the link, not its target: a link is always
        ``is_dir=False`` and carries the link's own size, and READING that entry
        never yields the target: a read refuses a path through a link
        (:class:`~.errors.SymlinkRefusedError`), or misses when the link loops — so
        the size a listing publishes is never contradicted by what reading it
        yields. A dangling link and a link loop
        are therefore ordinary entries, not failures and not omissions: neither
        vanished, so neither is the case above. The Worker's running-server listing
        does not follow a link either and gives the link's own size, but it reports
        the entry as a symlink, where the at-rest file browser shows a file.

        Passing a link's own path back to THIS method is the same question and
        gets the same answer: the leaf is not followed, so listing a link to a
        directory raises :class:`~.errors.SymlinkRefusedError` rather than
        returning the target's children. It has to be,
        because both answers are taken inside one request — a download picks its
        single-file / directory-zip branch by probing exactly this method on the
        entry's own path, and a probe that followed the link would zip a subtree for
        an entry the same listing draws as a file. A link to a directory is
        therefore a visible entry that is not navigable and not downloadable,
        which is what the running-server browser already does with it.

        The refusal is per COMPONENT, not per leaf: listing
        ``alias/inner`` is refused too, so a browser gets one answer for a
        link-bearing path whether the server is at rest or running. A link that
        escapes the server root is still the traversal refusal, never this one:
        containment is decided first.
        """

    @abc.abstractmethod
    async def path_exists(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> bool:
        """True if anything already occupies ``rel_path`` in ``current/``.

        The question a never-clobber pre-check asks before a rename/move: is this
        NAME taken? Not "can I read it", not "can I list it" — a name is taken by
        whatever sits at it, including something no read will return. On a backend
        with symlinks that means the link itself counts and is NOT followed: it is
        the entry :meth:`list_dir` shows in the parent, so a name the user can see
        is a name a caller can refuse to overwrite. A dangling link and a link loop
        occupy their names too.

        Composing this out of the read methods is not possible and must not be
        attempted: reading a symlink dirent is refused (:meth:`read_file`) and so is
        listing one (:meth:`list_dir`), so a probe built from them reports "free"
        for an occupied name — and the caller then writes through the link onto
        whatever it points at. Answering the parent listing instead only moves the
        blind spot: the parent may itself be a link, whose listing is that same
        refusal, while the name is still occupied under it.

        Resolution therefore matches a READ exactly, including its per-component
        symlink rule: a symlink ABOVE the leaf raises
        :class:`~.errors.SymlinkRefusedError`, because no read can
        reach such a path any more and so nothing there needs protecting from a
        clobber. Only the LEAF is described as itself. Containment runs first, so a
        path escaping the server root raises
        :class:`~.errors.PathTraversalError` rather than answering. Never raises
        for a path that simply is not there, including one no backend can name
        (over-long): absent is ``False``, not an error.

        A server with no published working set holds nothing, so every path but
        the (empty) root answers ``False``.

        A rename whose DESTINATION names a leaf link is therefore refused here (the
        name is occupied), never landing on the link's target — the never-clobber
        counterpart to :meth:`delete_file` acting on the link dirent.
        """

    @abc.abstractmethod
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
        """Edit one file in ``current/``, retaining the prior version first.

        Captures the previous content into ``versions/`` (Section 5) *before*
        overwriting, then writes atomically (Section 4.4) so a concurrent read never
        sees a torn file, nor a listing the write's bytes under any name but the
        target's. A captured version records ``origin`` when one is given. When the
        file's last edit failed before it changed anything, this capture replaces
        the version that edit captured, so repeating a failed edit adds no version
        (Section 5).

        With ``keep_version=False`` nothing is captured: a managed plugin jar is
        large, and no rollback can restore one (Section 5).

        ``data`` is the file's bytes, or a binary file read once, from where it
        stands to its end, a chunk at a time: an upload hands over
        the part its request spooled, so the file is never all in memory.

        Raises :class:`~.errors.PathIsADirectoryError` when ``rel_path`` names a
        directory.
        """

    @abc.abstractmethod
    async def delete_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        """Delete one file from ``current/``, retaining the prior content first.

        Captures the current content into ``versions/`` (Section 5) *before*
        removing the file, so a delete is reversible the same way an edit is
        (rollback restores the captured version). The version records ``origin``
        when one is given. It replaces the version of a last edit that failed
        before it changed anything, and ``keep_version=False`` captures nothing,
        as on :meth:`write_file`. Raises
        :class:`~.errors.NotFoundError` for a missing path so a no-op delete is
        not silently reported as a success.

        A leaf SYMLINK is the exception: the dirent is unlinked
        directly — working, dangling and looping links alike — never the target it
        points at, and NO version is captured, because a link has no Port-readable
        content to retain (:meth:`read_file` refuses it). Rollback is therefore
        asymmetric here: deleting a file is reversible, deleting a link is not.
        This is the one delete the file browser needs on a link: the listing shows
        the entry (:meth:`list_dir`), so the delete button must remove it.
        """

    @abc.abstractmethod
    async def delete_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        """Recursively delete a directory subtree from ``current/``.

        Unlike :meth:`delete_file`, a directory delete does **not** capture
        per-file versions: file versioning is the fine-grained single-file-edit
        mechanism (Section 5), whereas whole-subtree recovery is what backups
        (Section 3.3) exist for; capturing a version per member of an arbitrarily
        large subtree would be a storage-amplification bomb for no design benefit.
        Raises :class:`~.errors.NotFoundError` for a missing directory — and for a
        leaf SYMLINK to a directory, which is never a directory dirent under lstat
        (matching the listing's ``is_dir=False``), so this misses rather than
        deleting the subtree it points at. A leaf link is deleted
        through :meth:`delete_file` instead.

        **Crash-atomicity:** the deletion is not crash-atomic
        across the subtree. fs uses ``shutil.rmtree`` (per-member unlinks);
        object uses a per-object delete loop. A crash mid-op leaves a
        partially deleted subtree at the advanced generation. Recovery: re-run the
        same delete (converges) or restore a backup (STORAGE.md Section 3.3).
        """

    @abc.abstractmethod
    async def rename_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        """Rename/move a single file within ``current/``.

        No version capture on either side: this is a pure rename with no content
        change, so retaining versions would waste storage (the bytes are
        identical). The caller's content-addressed cache (plugin JARs) or backups
        cover recovery. Raises :class:`~.errors.NotFoundError` for a missing
        source file. A file already at ``to_path`` is replaced; a directory there
        raises :class:`~.errors.PathOccupiedError`.

        Atomic on fs (``rename(2)``); on object backends it is a copy+delete
        pair — not crash-atomic.
        """

    @abc.abstractmethod
    async def rename_dir(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        """Rename/move a directory within ``current/``.

        Like :meth:`delete_dir`, no per-file version capture: whole-subtree
        recovery is the backups' job (Section 3.3). Raises
        :class:`~.errors.NotFoundError` for a missing source directory. Unlike
        :meth:`rename_file`, it never replaces: any entry already at ``to_path``
        — a file, or a directory, empty or not — raises
        :class:`~.errors.PathOccupiedError` with nothing moved.

        Atomic on fs (``rename(2)``); on object backends it is a per-object
        copy+delete loop — not crash-atomic.
        """

    @abc.abstractmethod
    async def subtree_extent(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        max_depth: int,
    ) -> SubtreeExtent:
        """Measure the subtree of the directory ``rel_path`` in ``current/``.

        A directory rename judges the names it creates by it: every name below
        the destination is the destination plus a path below the source. Only
        ``rel_path`` is resolved, as :meth:`list_dir` resolves it; what lies
        below is measured as stored, without a resolve per name, so a name no
        ``RelPath`` can spell (a C0 or DEL character) counts like any other, and
        on object so does the ``.dir`` marker :meth:`make_dir` writes, which a
        move carries. A path's bytes are its object key's
        (``member_name.key_bytes``). A symlink below is a name and is not
        followed.

        No name more than ``max_depth`` levels below is measured, ``max_depth``
        being at least 1: a subtree that reaches that level answers it as its
        ``depth``, which is all a move needs to know once the level makes it too
        deep. So the fs walk, by directory descriptor so that no absolute path
        bounds it, holds at most ``max_depth`` descriptors and a listing's. One
        prefix listing on object. Raises :class:`~.errors.NotFoundError` for a
        path that is not a directory, and on fs
        :class:`~.errors.StorageUnavailableError` for a transient fault (the
        adapter's errno posture); a standing one propagates, as at its other
        doors.
        """

    @abc.abstractmethod
    async def make_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        """Create an (empty) directory in ``current/``.

        fs / remote-fs materialize a real empty directory. **Object storage has no
        real directories** — a directory exists only as the shared key-prefix of
        its files (Section 7.3), so an *empty* directory has no key to make it
        visible; ``make_dir`` writes a zero-byte ``.dir`` marker object under the
        prefix so the directory shows up in listings. ``list_dir``
        filters the marker out of its entries, but the marker is a real object: it
        rides the hydrate tar to the Worker (a literal ``foo/.dir`` file appears in
        the live working directory), is re-packed into the next snapshot, and is
        carried into backups/restores. Idempotent: creating an existing directory is
        fine. See STORAGE.md Section 3.4 for the full lifecycle note.
        """

    def open_search_view(
        self, community_id: CommunityId, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[SearchView]:
        """Open a read-only view for a walk that reads thousands of files.

        It answers as this store's own ``list_dir`` and ``read_file`` do, which is what
        the default does. A store for which each of those calls has a fixed cost pays it
        once for the whole view instead.
        """

        return contextlib.nullcontext(_StoreSearchView(self, community_id, server_id))

    @abc.abstractmethod
    def open_working_set_view(
        self, community_id: CommunityId, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[WorkingSetView]:
        """Open a pinned read-only view of the current working set.

        The returned async context manager acquires an active-reader lease on
        ``__aenter__`` and releases it on ``__aexit__``. All ``list_dir`` and
        ``open_file_stream`` calls through the view resolve against the snapshot
        that was live at enter time, so a concurrent publish cannot tear the walk.

        An unpublished server (no ``current`` pointer) yields a view whose root
        ``list_dir(".")`` returns ``[]`` and file reads raise
        :class:`~.errors.NotFoundError`.
        """


class _StoreSearchView(SearchView):
    def __init__(
        self, store: FileStore, community_id: CommunityId, server_id: ServerId
    ) -> None:
        self._store = store
        self._scope = (community_id, server_id)

    async def list_dir(self, rel_path: RelPath) -> list[DirEntry]:
        return await self._store.list_dir(*self._scope, rel_path)

    async def read_file(self, rel_path: RelPath) -> bytes:
        return await self._store.read_file(*self._scope, rel_path)


class FileVersionStore(abc.ABC):
    """Port slice: file version retention / rollback (STORAGE.md Section 3.5)."""

    @abc.abstractmethod
    async def list_file_versions(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> list[FileVersion]:
        """List retained prior versions of a file, newest-first.

        Each with its size and the origin its capture recorded, or ``None`` when
        it recorded none or its record does not read (Section 5).
        """

    @abc.abstractmethod
    async def retain_file_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
    ) -> VersionId | None:
        """Retain the current ``current/`` bytes of a file as a version, deduped.

        Capture the file's current authoritative content into ``versions/``
        (Section 5) the same way :meth:`FileStore.write_file` does on overwrite,
        but **skip the capture when those bytes equal the newest retained
        version** (compared by size, then content hash, so two large identical
        blobs are not held in memory at once). This is the retain-only-if-changed
        primitive a running-server edit's authoritative snapshot uses
        so repeated identical snapshots do not churn the bounded version ring and
        evict genuinely distinct at-rest versions.

        A missing file (no authoritative copy yet) is a no-op (there is nothing to
        retain), mirroring how a running edit of a not-yet-published file proceeds
        unversioned. A leaf SYMLINK is likewise a no-op: a link has no
        Port-readable content to retain, matching the read refusal, so the link's
        target is never captured. Unlike :meth:`FileStore.write_file`, this never
        mutates ``current/`` — it only manages the version ring.

        Returns the id of the version it captured, ``None`` when it captured
        none. The capture records no origin: the running edit it is for has not
        happened yet, so :meth:`record_file_version_origin` records one once it
        has.
        """

    @abc.abstractmethod
    async def record_file_version_origin(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        origin: VersionOrigin,
    ) -> None:
        """Record ``origin`` beside a version :meth:`retain_file_version` captured.

        A running edit records who changed the file away from the version only
        once the Worker has accepted the edit, so a refused one names no user
        (Section 5). A version no longer in the file's ring, as one
        the retain's own prune removed at retention 0, or never in it, gets none:
        no sidecar outlives its version.
        """

    @abc.abstractmethod
    async def read_file_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        """Read a specific retained version (preview/diff before rollback).

        With ``max_bytes``, a version larger than that is
        :class:`~.errors.FileTooLargeToReadError`, as :meth:`FileStore.read_file`
        refuses a file.
        """

    @abc.abstractmethod
    async def rollback_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        *,
        origin: VersionOrigin | None = None,
    ) -> None:
        """Restore a file to a retained version.

        Implemented as a :meth:`FileStore.write_file` of the old content, so the
        pre-rollback content is itself retained (rollback is reversible), with
        ``origin`` recorded.
        """


class Storage(
    WorkingSetStore,
    JarStore,
    BackupStore,
    FileStore,
    FileVersionStore,
    abc.ABC,
):
    """The full ``Storage`` Port: the composition of all five slices (Section 3).

    A concrete adapter (``FsStorage`` or ``ObjectStorage``) implements every
    operation; a use case may depend on one slice. The crash-recovery sweep
    (Section 4.3) is an adapter operation, not part of the abstract contract — it
    is keyed off the live ``current`` target and exposed on the concrete adapter
    for the startup lifespan hook and the periodic sweep loop.
    """
