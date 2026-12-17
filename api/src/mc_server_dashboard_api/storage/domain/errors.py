"""Domain errors for the storage context.

Raised by the :class:`~.port.Storage` Port's value objects and adapters on
invariant or policy violations (a rejected traversal path, a missing key, an
incomplete transfer refused at publish). They carry no framework type and are
translated to transport errors at the edge.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mc_server_dashboard_api.storage.integrity.region import (
        MissingRegionReport,
        WorkingSetReport,
    )


class StorageError(Exception):
    """Base class for storage-context invariant/policy violations."""


class PathTraversalError(StorageError):
    """A caller-supplied ``rel_path`` escaped (or could escape) the server root.

    Raised by :class:`~.value_objects.RelPath` validation and by the adapter's
    canonicalize-then-contain check (STORAGE.md Section 6) for absolute paths,
    ``..`` components, or a symlink that resolves outside the server's
    ``current/`` root. The rejection is explicit, never a silent clamp.
    """


class PathIsADirectoryError(PathTraversalError):
    """A ``write_file`` target names a directory (issue #4608).

    Both backends refuse to write file bytes over a directory (issue #542): the fs
    adapter finds a directory at the name, the object adapter finds keys under the
    name's prefix. A subclass of :class:`PathTraversalError`, so every caller that
    refuses it as an invalid path still does; the servers seam names it apart so
    that a start whose player-group file is a directory can say so.
    """


class SymlinkRefusedError(StorageError):
    """A ``rel_path`` resolves through a symlink at some component (issue #2432).

    A symlink in a working set is unsupported, full stop, including at rest: it can
    only get there out of band (an operator over SSH), because uploads refuse
    symlink members, hydrate rejects them and the Worker's snapshot tar skips them.
    Every Port operation therefore refuses a path with a symlink at ANY component
    rather than following it — the rule the Worker's running-server path already
    enforces per component, so one browser click gets the same answer at rest and
    while running.

    Deliberately DISTINCT from :class:`PathTraversalError`, not a subclass of it.
    The two verdicts are ordered — containment is decided first, so a link out of
    the root reports the escape rather than this refusal — and an ordering that a
    subclass relation could satisfy either way is an ordering no test can pin.

    The seam maps it to the ``symlink_refused`` 422 the Worker's
    ``FileAccessReasonSymlinkRefused`` already produces, so the reason (and the
    sentence the browser shows) is shared rather than duplicated.
    """


class NameTooLongError(StorageError):
    """A mutation's DESTINATION name exceeds what the backend can name (issue #2433).

    ``RelPath`` bounds neither component nor total length, so a name past the fs
    ``NAME_MAX`` arrives from an ordinary client request. A read models such a name
    as a miss (a name that long can hold nothing, #2394), but a mutation's is not a
    miss — the name the caller GAVE cannot be created — so it is a client error: the
    seam maps it to :class:`~...servers.domain.errors.InvalidFilePathError` (422,
    reason ``name_too_long``) rather than the read side's 404.

    An over-long SOURCE (delete, rename-from) stays a miss (:class:`NotFoundError`,
    matching reads); only a destination name the mutation is asked to create raises
    this. Distinct from :class:`PathTraversalError` — the name is contained and
    syntactically fine, merely too long for this backend to hold.

    An fs / remote-fs realization: object storage keys carry no ``NAME_MAX``, so the
    condition never arises there and this is never raised by the object adapter
    (STORAGE.md Section 7.3), exactly as the symlink refusal is vacuous there.
    """


class PathOccupiedError(StorageError):
    """An existing entry occupies a path component a mutation needs (issue #2433).

    ``make_dir`` / ``write_file`` / a rename destination has to create or descend
    through a directory, but a regular file already sits at that name (``EEXIST`` on
    the target, ``ENOTDIR`` on an ancestor). A file rename whose destination is a
    directory is the same case (``EISDIR``, issue #4351), and so is a directory
    rename onto any existing entry, a directory included (issue #3030). The raw
    errno used to escape as a 500; it is a conflict — something is in the way —
    so the seam maps it to
    :class:`~...servers.domain.errors.FileAlreadyExistsError` (409), matching
    the never-clobber 409 a rename onto an existing destination already returns.

    Object storage has no real directories — a directory is only the shared
    key-prefix of its files (STORAGE.md Section 7.3) — so the object adapter checks
    for itself: it raises this for a file key at a component the mutation needs as
    a directory (issues #4318, #4324), and for a file rename onto a name that is
    such a prefix (issue #4351). Either would otherwise leave the name as both a
    file and a directory. It raises this as well for a directory rename onto such
    a prefix, which its copy loop would otherwise merge into (issue #3030).
    """


class NotFoundError(StorageError):
    """The targeted blob does not exist.

    Raised by reads (file, file version, JAR, hydrate source) and by
    backup/restore when the key/path/version is unknown for the given scope.
    """


class FileTooLargeToReadError(StorageError):
    """A whole-bytes read refused: the file is larger than the caller's cap.

    :meth:`~.port.FileStore.read_file` and
    :meth:`~.port.FileVersionStore.read_file_version` raise it, given
    ``max_bytes``, from the size the backend reports for the file (an fs
    ``fstat``, an object ``HEAD``), before any byte of it is read (issue #5044).
    An object read also refuses once its ``GET`` delivers more than
    ``max_bytes``, since a write can replace the object between the two.
    """


class StorageUnavailableError(StorageError):
    """A storage backend failed or was unreachable during an operation (#2555).

    The backend-agnostic "the store is unavailable, retry" outcome: a transient
    fault that a retry can plausibly clear, as opposed to a missing key, a corrupt
    working set, or a standing misconfiguration. The servers backup seam maps it to
    ``503 storage_unavailable`` (issue #2378), so both storage backends produce the
    identical wire response for the identical fault.

    Each backend raises it at its own adapter boundary from the fault vocabulary it
    speaks: the object client from a backend 5xx / transport failure (via
    :class:`ObjectStoreUnavailableError`), the fs adapter from a transient I/O errno
    (EIO / device-gone / stale-mount — see ``_STORE_UNAVAILABLE_ERRNOS`` in the fs
    adapter for the mapping and its deliberate exclusions).
    """


class ObjectStoreUnavailableError(StorageUnavailableError):
    """The object-store backend failed or was unreachable during an operation (#2270).

    Raised at the object-client adapter boundary when the S3 client surfaces a
    transport failure or a backend service error that is not one of the modelled
    storage outcomes (a missing key, a corrupt working set, an incomplete transfer):
    a ``botocore`` ``ClientError`` such as SeaweedFS's HTTP 500 ``InternalError`` on
    ``UploadPart`` (the 2026-07-23 incident), or a connection/timeout transport error
    (``EndpointConnectionError``, ``ConnectTimeoutError``, ``ReadTimeoutError``, ...).

    Raised on the READ operations too — ``get_object`` at request initiation,
    ``head_object``, ``list_objects``, ``copy_object`` (issue #2376) — not only on the
    writes. Reads and writes apply one rule: only a backend 5xx or a transport
    failure, so a 403 ``AccessDenied`` keeps its own semantics instead of reading as a
    retryable outage (issue #4817).

    Translating it here keeps the raw third-party ``botocore`` type from crossing the
    Storage Port boundary, so callers receive a typed, categorizable storage error
    rather than an untranslated exception; the originating error is preserved as the
    ``__cause__`` for the traceback logged at the edge.
    """


class StorageUnreachableError(StorageUnavailableError):
    """The store gave no answer at all, so it is not one object failing (#3871).

    The narrower half of :class:`StorageUnavailableError`. A store that answered,
    with a fault of its own or a refusal, may well serve the next object; one that
    did not answer will not, and every further request waits out the same timeouts.
    That is the difference a GC pass acts on: it skips an object whose delete failed
    and goes on, but ends the pass on this type.

    The object client raises it as :class:`ObjectStoreUnreachableError`. The fs
    adapter's ``delete_jar`` raises it for an errno that says the device or the
    remote-fs mount's transport is gone (``_STORE_UNREACHABLE_ERRNOS``).
    """


class ObjectStoreUnreachableError(ObjectStoreUnavailableError, StorageUnreachableError):
    """The object store gave no HTTP response at all (#3871).

    Raised by the object client for a transport failure (connection refused, a
    connect or read timeout, a dropped connection) once botocore's own retries are
    spent: on ``delete_object``, and on the reads that fail before a body starts
    (``get_object``, ``head_object``, ``list_objects``, ``copy_object``). The
    uploads, and a body that fails mid-stream, still raise the wider
    :class:`ObjectStoreUnavailableError` for it. A subclass of both parents, so
    every handler of the wider object-store type still catches it.
    """


class ObjectKeyUnencodableError(StorageError):
    """An object key that is not UTF-8, so no request can carry it (issue #4503).

    botocore encodes a key as UTF-8 while it builds the request, so a key holding
    a surrogate escape (a name byte that is not UTF-8) raises ``UnicodeEncodeError``
    before anything is sent. The object client raises this for it instead. It is
    permanent, not :class:`StorageUnavailableError`: no retry changes the key.

    The adapter escapes such a name in the keys it writes (STORAGE.md Section
    7.3), so only a name looked up or written under a snapshot prefix from before
    the escaping reaches this.
    """


class ArchiveUnreadableError(StorageError):
    """A stored backup archive's bytes could not be read back in full (issue #2371).

    Raised by the object backend's ``check_backup_health`` readability probe when
    streaming the stored object end to end does not reproduce a complete archive:
    the delivered byte count disagrees with the length ``HEAD`` declares, the gzip
    stream never reaches its trailer, or the trailer's CRC32/ISIZE no longer
    describes the payload (silent bit-rot). Such a backup is unrestorable — the
    same read path backs restore — so the sweep quarantines it.

    Also raised wherever an archive is extracted — ``restore_backup`` on both
    backends and the fs ``check_backup_health`` — when its bytes do not read back
    as a gzip-compressed tar: truncated, or damaged gzip / tar framing (issue
    #3230). Both backends raise it as well for an archive that reads but holds
    a member its extraction refuses — an unsafe path (issue #3237), or on the fs
    backend a link (issue #3371): nothing can be restored from that either,
    override or not.

    Deliberately distinct from :class:`IntegrityCheckError` ("the archived world is
    structurally corrupt") and from :class:`ObjectStoreUnavailableError` ("the store
    could not serve the request"): the bytes are gone, which is neither a verdict
    about the world's contents nor a transient backend condition.
    """


class ArchivePropertiesTooLargeError(ArchiveUnreadableError):
    """A backup archive holds a root ``server.properties`` past 4 MiB (issue #5065).

    The member rule refuses it (``archive_member.is_oversized_root_properties``),
    on both backends, in restore and the health probe. It is an
    :class:`ArchiveUnreadableError`, so every reader reaches the same verdict;
    the subclass lets the servers seam tell the user why, since a backup the
    platform writes holds one when its working set did.
    """


class ArchiveTooLargeError(StorageError):
    """A backup archive's members inflate past the restore decompressed-size cap.

    The compressed archive body is bounded on the way in, but a gzip member can
    expand ~1000x; restore extraction counts the cumulative DECOMPRESSED bytes and
    refuses an archive that exceeds the adapter's ``max_restore_bytes`` before it
    can fill the disk (gzip-bomb defence, issue #287). A member whose header
    under-reports its size cannot slip past, but not because the bound counts
    actual bytes: ``tarfile`` never delivers more of a member than the size it
    parsed (for a GNU sparse member, the declared real size), so the bytes after
    that are read as the next header, not as the member's data. The bound
    counts every byte of the decompressed stream, as the upload gate does
    (issue #3859), so ``create_backup_from_current`` raises it too, for a working
    set whose archive would be past the cap: it writes no backup that could not
    be restored or uploaded again. It raises it as well for a working set whose
    archive would hold more members than the backup upload gate's entry cap
    (issue #3932).
    """


class IncompleteTransferError(StorageError):
    """A snapshot commit was attempted without a proven-complete transfer.

    ``commit_snapshot`` refuses to publish a staging area that the data plane has
    not signalled complete (STORAGE.md Section 4.1); publishing a partial copy is
    the exact defect the atomic-publish protocol forbids (FR-DATA-6).

    The same gate also refuses an *empty* staging area even when the transfer
    completed cleanly: a worker packing an empty working set is a bug signal,
    never a valid snapshot. The snapshot endpoint surfaces this as
    ``400 empty_snapshot`` (STORAGE.md Section 8).
    """


class SnapshotHandleError(StorageError):
    """A snapshot handle was used out of its valid lifecycle.

    Raised when a handle is reused after commit/abort, or when its staging area
    has vanished (already aborted or swept). Keeps the two-phase protocol honest.
    """


class StaleGenerationError(StorageError):
    """The store advanced past the publisher's base during the upload window (#899).

    The data-plane publish guard evaluates the base-generation claim ONCE, before
    the (multi-minute) upload stream. ``commit_snapshot`` re-checks it: if the
    authoritative generation advanced past the base the guard validated against
    (an at-rest edit or a backup restore landed AFTER the guard passed), publishing
    the just-uploaded staging would silently clobber that newer authoritative copy
    with stale progression. The commit refuses fail-closed — the staging is
    discarded and ``current`` keeps the newer copy — so the Worker re-bases on its
    next start (the same convergence as the pre-stream refusal). The re-check runs
    under the same per-server serialization the generation bump uses, so an edit
    cannot interleave between the re-check and the pointer flip.

    Carries the ``expected_base`` the guard validated against and the ``current``
    the re-check observed, so the edge can surface the same machine-readable
    ``409 stale_generation`` contract the pre-stream guard uses.
    """

    def __init__(self, expected_base: int, current: int) -> None:
        self.expected_base = expected_base
        self.current = current
        super().__init__(
            f"working-set generation advanced during upload: base {expected_base}, "
            f"store now at {current}"
        )


class PrunedStoreError(StaleGenerationError):
    """A commit was refused because a concurrent delete pruned the store (#921).

    A specialization of :class:`StaleGenerationError` for the one stale outcome
    that is not an ordinary advance: the generation moved past the commit's
    ``expected_base`` AND the store no longer has a live snapshot pointer. A publish,
    a restore and an edit all leave the pointer in place; only the delete-retention
    prune (``prune_to_final_snapshot``, issues #777/#1704) advances the generation
    while removing it (#3434), so that pair is the unambiguous signature of a
    concurrent delete/prune that ran under the per-server lock during the upload
    window — the working set was deleted, not superseded.

    Being a subclass, every existing ``except StaleGenerationError`` keeps catching
    it; the edge catches it FIRST to surface a distinct, accurate contract (the
    working set was deleted mid-upload) instead of the misleading "generation
    advanced" message. It carries the same ``expected_base``/``current`` fields.
    """


class PublisherFencedError(StorageError):
    """The commit's publisher fence refused the publish (issue #3544).

    ``commit_snapshot`` awaits the caller's fence under the per-server lock,
    immediately before the publish. A refusal means the publisher may no longer
    publish (the data plane: it is no longer the assigned Worker). The staging is
    discarded and the generation is not bumped.
    """


class RestorePartiallyPublishedError(StorageError):
    """A restore published the backup, then a later step inside it failed (#3564).

    ``restore_backup`` flipped ``current`` onto the restored working set, and the
    call then failed before returning: on fs the directory fsync that makes the
    flip durable, on object a pointer write that the store applied but whose
    response was lost. The restored bytes are live, so the caller must not treat
    the call as a restore that published nothing. The generation was advanced
    before the flip, so it already names the restored working set.

    ``report`` is the extracted working set's report, the value a successful
    restore returns, so a forced corrupt publish keeps its identity. ``cause`` is
    the failed step's error: :class:`StorageUnavailableError` for a transient
    backend fault.
    """

    def __init__(self, cause: Exception, report: WorkingSetReport) -> None:
        self.cause = cause
        self.report = report
        super().__init__(f"restore published, then failed: {cause}")


class RestorePublicationUnknownError(StorageError):
    """A restore's flip failed, and whether it published is unknown (issue #3564).

    The flip raised, and no read could confirm what ``current`` names: on the
    object backend every pointer re-read failed after a failed pointer write; on
    fs the link read after a failed replace of ``current`` failed, or named
    neither the restored nor the prior snapshot. The flip may have landed (a lost
    response, or a remote filesystem applying a rename it reports failed), so the
    restored working set may be live: the caller handles it as a publication
    rather than a restore that published nothing. Deliberately distinct from
    :class:`RestorePartiallyPublishedError`, which a read confirmed. ``cause`` is
    the flip's failure and ``report`` the extracted working set's report.
    """

    def __init__(self, cause: Exception, report: WorkingSetReport) -> None:
        self.cause = cause
        self.report = report
        super().__init__(f"restore may have published: {cause}")


class IntegrityCheckError(StorageError):
    """A working set failed the structural ``.mca`` integrity gate (issue #739).

    The authoritative-create direction is fail-closed: before a snapshot is
    published and before a backup archive is written, the staged/current working
    set is walked for structurally corrupt region files (issue #738). Any corrupt
    ``.mca`` refuses the operation so a crash-corrupted world cannot poison the
    published snapshot or a new backup; the prior ``current`` is left untouched
    (STORAGE.md, #703 last-known-good retention).

    Carries the structured :class:`~...integrity.region.WorkingSetReport` so a
    caller can surface *why* — the corrupt-file count and per-file reason codes.
    """

    def __init__(self, report: WorkingSetReport) -> None:
        self.report = report
        corrupt = len(report.corrupt)
        super().__init__(
            f"working set failed integrity check: {corrupt} corrupt region file(s)"
        )


class MissingRegionsError(StorageError):
    """A publish would drop SOME-but-not-ALL region files of a live dimension (#854).

    The structural ``.mca`` gates (#739/#749) validate only files that EXIST, so a
    vanished region file is structurally valid absence: it publishes/restores fine
    and Minecraft silently regenerates the chunks. This gate compares the staged
    region-file set against the prior ``current/`` set per region-bearing directory
    and refuses fail-closed when a directory that still has regions LOST some of
    them (the partial-loss corruption signature). A directory whose regions are ALL
    gone is a legitimate full-dimension/world delete and is allowed — so deleting a
    dimension is the documented override path for an intentional shrink; only a
    partial loss is refused, leaving ``current`` untouched (last-known-good, #703).

    Only a snapshot commit is gated. A backup restore is not (issue #3446): it is an
    operator-chosen rollback to a complete backup, which legitimately holds fewer
    regions than the world it replaces.

    Carries the structured :class:`~...integrity.region.MissingRegionReport` so a
    caller can surface *which* directories lost *which* region files.
    """

    def __init__(self, report: MissingRegionReport) -> None:
        self.report = report
        affected = len(report.partial_loss)
        super().__init__(
            f"working set is incomplete: {affected} dimension(s) lost region files"
        )
