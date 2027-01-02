"""Domain errors for the servers context.

Raised by the domain, the use cases and the adapters behind the Ports. They carry no
framework type and are translated to transport errors at the edge.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Annotation only: each of these imports this module.
    from mc_server_dashboard_api.servers.domain.control_plane import (
        CommandStatus,
        NoWorkerState,
        PinnedWorkerState,
    )
    from mc_server_dashboard_api.servers.domain.plugin import ServerPlugin


class ServerError(Exception):
    """Base class for servers-domain invariant/policy violations."""


class InvalidServerNameError(ServerError):
    """A server name failed its validation rules (e.g. blank)."""


class InvalidServerFieldError(ServerError):
    """A required server text field (edition, version, type) was blank."""


class UnknownServerTypeError(ServerError):
    """The ``server_type`` is not a supported one (CHECK enum)."""


class UnsupportedEditionError(ServerError):
    """The ``mc_edition`` is not supported.

    The version catalog is Java-edition-only, so create accepts ``mc_edition == 'java'``
    and rejects anything else. The edge maps this to a 422.
    """


class ServerNotFoundError(ServerError):
    """The targeted server does not exist in the community.

    Raised by read/update/delete when the id is unknown or, security-critically,
    belongs to a *different* community (cross-community access): reported as
    not-found so no signal about another community's servers leaks (FR-COMM-3).
    """


class ServerNameAlreadyExistsError(ServerError):
    """Creation/rename hit the per-community server name uniqueness constraint."""


class PermissionDeniedError(ServerError):
    """The caller lacks a permission the operation requires.

    Raised where the use case decides: a server edit, a schedule write and a server's
    Worker pin. :attr:`permission` names the missing one, so the edge can carry it in
    the 403 ``permission`` member. A resource-pack delete raises it too, for a caller
    who neither uploaded the pack nor is a platform admin; it names the pack instead.
    """

    def __init__(self, permission: str) -> None:
        super().__init__(permission)
        self.permission = permission


class PortOutOfRangeError(ServerError):
    """An explicit ``game_port`` fell outside the configured range.

    The configurable assignable range is ``ports.range_start..range_end``
    (CONFIGURATION.md Section 5.8); a port below or above it is rejected before anything
    is written. The edge maps this to 422.
    """


class PortAlreadyTakenError(ServerError):
    """A port is already held by another server, or is reserved.

    Game ports and Bedrock ports are each unique deployment-wide. A requested game port
    already assigned or reserved, or an allocated one a concurrent write took first, is
    a conflict, distinct from an out-of-range value. The edge maps this to 409.
    """


class PortRangeExhaustedError(ServerError):
    """Auto-assignment found no free port in the configured range.

    Every port in ``ports.range_start..range_end`` is taken or reserved, so create
    cannot assign one, or every one in the Bedrock window is taken, so a Geyser install
    or a restore cannot. A transient capacity condition (deleting a server releases its
    ports), so the edge maps this to 503.
    """


class WorkingSetSeedFailedError(ServerError):
    """A working-set write the server depends on failed.

    The edge maps this to 503 ``seed_failed``. A create or an import raises it once the
    server row has committed, when a write of the working set or the write that ends the
    creation failed. The row is left in place, and its creation did not finish, so it
    cannot start (:class:`ServerCreationIncompleteError`): delete it and create or
    import it again.

    A server update, a resource-pack assign and a restore raise it too, when
    ``server.properties`` could not be rewritten once the change had committed or the
    backup had been published: that change stands. A start raises it too, when it cannot
    regenerate a player file a group change left stale. Nothing has committed there: the
    start is refused before its desired-state flip, and retrying it makes the write
    again. A directory at the file's name is :class:`LaunchFileIsADirectoryError`
    instead.

    ``server_id`` names the server the failed write was for, so the create and
    import edges can audit the row they committed but never got back.
    ``server_deleted`` says a create or import found that row gone
    after the failure: once its lifecycle lock is lost, a delete can take the
    lock and remove the server, which leaves nothing to open.
    ``committed`` is false where an operation could not finish the steps an interrupted
    restore or plugin change left: it is refused before it changed anything of its own.
    """

    def __init__(
        self, server_id: str, *, server_deleted: bool = False, committed: bool = True
    ) -> None:
        super().__init__(server_id)
        self.server_id = server_id
        self.server_deleted = server_deleted
        self.committed = committed


class CreationWithoutBedrockPortError(WorkingSetSeedFailedError):
    """An import or a modpack creation that brings Geyser found no free Bedrock port.

    The row has committed and its creation did not finish, as for the other failures,
    but creating the server again fails the same way until a port is free. So the edge
    maps this to 503 ``bedrock_port_range_exhausted``, which says what to do first.
    """


class LaunchFileIsADirectoryError(ServerError):
    """A start could not regenerate a player-group file: a directory is at its name.

    The start's regeneration of ``ops.json`` or ``whitelist.json`` met a directory in
    the stored files, where :class:`WorkingSetSeedFailedError` would invite a retry that
    cannot succeed. The edge maps it to the 409 ``launch_file_is_a_directory`` the
    Worker's refusal of the same write answers. Nothing has started; the user deletes
    the directory and starts again.
    """


class InvalidSnapshotIntervalError(ServerError):
    """A per-server snapshot-interval override was invalid (FR-DATA-7).

    The override (``config['snapshot_interval_seconds']``) must be a positive
    integer at least ``snapshot.min_interval_seconds`` (the thrash floor,
    CONFIGURATION.md Section 5.4) and at most one year (``MAX_OVERRIDE_SECONDS``);
    anything else is rejected, and the edge maps this to 422.
    """


class InvalidMemoryLimitError(ServerError):
    """A per-server memory limit was invalid (per-server resources).

    The limit (``config['memory_limit_mb']``, in mebibytes) must be a positive
    integer (``bool`` rejected) within the accepted range: at least
    ``MEMORY_LIMIT_FLOOR_MB`` (a Minecraft server needs real heap) and no more
    than ``MEMORY_LIMIT_CEILING_MB`` (an absurd value is a typo, not an intent).
    The edge maps this to 422.
    """


class InvalidCpuAllocationError(ServerError):
    """A per-server CPU allocation was invalid (per-server resources).

    The allocation (``config['cpu_millis']``, in millicores; 1000 = one core) is a
    *soft, rough* relative share, not a hard cap. It must be a positive integer
    (``bool`` rejected) within the accepted range: at least
    ``CPU_ALLOCATION_FLOOR_MILLIS`` (below it the server's main tick thread cannot
    make progress) and no more than ``CPU_ALLOCATION_CEILING_MILLIS`` (an absurd
    value is a typo, not an intent). The edge maps this to 422.
    """


class RetiredConfigKeyError(ServerError):
    """A create/update carried a retired config key.

    A backup cadence is a ``backup`` schedule (DATABASE.md Section 8), and
    ``backup_interval_hours`` has no meaning, so a request carrying it is rejected
    rather than silently written into ``server.properties`` as a bogus override. The
    exception message carries the offending key. The edge maps this to 422.
    """


class ServerConfigChangedError(ServerError):
    """A config edit started from a config the server no longer has."""


class ServerNotStoppedError(ServerError):
    """An operation requiring a fully stopped server ran against a live one.

    A name, port or config edit (the snapshot interval aside), a deletion, a restore, a
    file rollback and a Worker pin are allowed only while the server is at rest
    (:meth:`Server.is_at_rest`, REQUIREMENTS.md Section 6.9).
    """


class InvalidLifecycleTransitionError(ServerError):
    """A lifecycle op was requested against an incompatible desired state.

    Starting a server whose desired state is already ``running``, or
    stopping/restarting one whose desired state is ``stopped``, is a conflicting
    transition (FR-SRV-2). The edge maps this to 409.
    """


class LifecycleTransitionConflictError(ServerError):
    """A concurrent lifecycle transition lost a compare-and-set race.

    The in-memory transition check admitted the op, but the persisted
    compare-and-set (UPDATE ... WHERE desired_state = expected, plus any
    transition precondition) matched no row: another concurrent transition
    already moved the server out of the expected state. The use case aborts
    *before* dispatching or touching placement-load counts so a lost race causes
    no double placement/dispatch; the edge maps this to 409 ``transition_conflict``.

    A start also raises it from the re-read just before it sends the start:
    the server, read again after the hydrate, is no longer desired-running
    on this start's Worker, or is gone. It raises it too when a write withdrew the
    start's intent since the start began, even if the row reads the same again.
    The start's own placement count may already be confirmed by then. It is not undone
    here, because the transition that moved the row owns that count; the start is simply
    not sent.

    A stop, and a release without the final snapshot, raise it too while another stop of
    the server, or an upload from the Worker they would release, is in flight.
    """


class SnapshotUploadInFlightError(ServerError):
    """A start did not hydrate its Worker: an upload from it was in flight.

    Before a start hydrates a Worker, it waits for that Worker's snapshot uploads
    of the server still being received or committed. One still was
    when the wait ran out, so nothing was sent to the Worker. The start keeps the
    server on that Worker and its running intent, and the reconciler retries it
    there; nothing is placed again. The edge maps it to 409 ``upload_in_flight``.
    """


class ServerBusyError(ServerError):
    """A gated operation could not acquire the per-server lifecycle lock in time.

    The at-rest-gated use cases and ``StartServer`` serialize on a per-server
    advisory lock. When the lock is already held by another in-flight
    lifecycle operation for the same server, a waiter bounds its wait:
    rather than block indefinitely — pinning a DB pool slot and risking process-wide
    pool starvation — it gives up after a short window and raises this. The
    condition is transient (the holder releases when its operation finishes), so the
    edge maps it to 409 ``server_busy`` and the caller can retry.
    """


class LifecycleLockLostError(ServerError):
    """The per-server lifecycle lock was lost while its operation still ran.

    The lock lives on a database session, and PostgreSQL releases it when that
    session ends (a dropped connection, a server restart) without telling the
    holder, so another lifecycle operation on the server can take it.
    A holder checks the lock before each write that relies on it and stops
    with this error rather than write outside the exclusion. Transient: the edge
    maps it to 503 ``lifecycle_lock_lost`` and the caller can retry.
    """


class ServerDeleteIncompleteError(ServerError):
    """A server delete failed after it began to remove Storage.

    Its working-set prune got past its lock check, so the delete changed the
    server's Storage, and then a step before the row delete's commit failed: the
    row stays. The edge audits the attempt as an ``error``, as an attempt that
    changed something, and answers as ``cause``, the failed step's own error,
    would be answered.
    """

    def __init__(self, server_id: str, *, cause: Exception) -> None:
        super().__init__(server_id)
        self.cause = cause


class StoreNotOwnedError(ServerError):
    """The store's owner marker does not name this database's installation.

    Raised by an operator command's pass that deletes or condemns what the store does
    not hold: it runs only while the marker (STORAGE.md Section 4.3) names the
    installation of the database it was pointed at. The message is the marker check's
    refusal.
    """


class ServerAssignedError(ServerError):
    """The server is at rest but still assigned to a Worker.

    A stop holds its Worker until the final snapshot settles and the server is
    released, and that snapshot may still publish over the store until then.
    So ``DeleteServer`` and every at-rest write to the working set
    refuse the row (:meth:`Server.not_quiescent_error`), and so do a manual backup
    and an export, whose archive would lack the snapshot. Unlike
    :class:`ServerBusyError` this does not clear by itself within seconds: the
    server stays assigned until that release, which can wait for the reconciler.
    The edge maps it to 409 ``server_assigned``, whose detail says
    to wait for the release and try again.
    """


class ServerPropertiesMissingError(ServerError):
    """A platform rewrite of ``server.properties`` found no file to rewrite.

    The at-rest working set is expected to carry a ``server.properties`` (create
    seeds it). When a rewrite that must preserve the file's other keys
    finds it absent, the platform refuses rather than republishing a file made of
    only the keys it was rewriting: that would leave the server with no
    ``rcon.password``, and the control plane could no longer quiesce, stop
    gracefully, query, or send console commands to it. The edge maps
    this to 409 ``server_properties_missing`` -- working-set state that is not what
    the platform expects, the same posture as ``eula_not_accepted``.

    ``committed`` says whether the change the rewrite served was already committed
    when the file turned out missing: the edge audits a committed
    change, since it stands despite the 409.
    """

    def __init__(self, server_id: str, *, committed: bool) -> None:
        super().__init__(server_id)
        self.committed = committed


class ServerCreationIncompleteError(ServerError):
    """The server's create seed or import did not finish.

    Its working set is only what was written before the creation failed or was
    interrupted, so a start would hydrate that: an import missing its region
    files would run, and Minecraft would generate the chunks they held.
    :class:`StartServer` refuses the row before it writes or places anything.
    The export refuses it too: its archive would import as a
    whole server that can start. The remedy is to delete the server and create
    or import it again. The edge maps it to 409 ``creation_incomplete``.
    """


class ServerPartlyDeletedError(ServerError):
    """The server's delete got past its working-set prune, and the row stayed.

    The delete packed the working set into ``final.tar.gz`` and began to remove
    the rest, then a step before its row delete's commit failed.
    A write to the working set would make a new one, and the retried delete
    would pack that over ``final.tar.gz``, the only copy of the world it kept.
    So every write to the working set refuses the row
    (:meth:`Server.not_quiescent_error`), and so do a start, a manual backup and
    an export. The remedy is to delete the server again. Not
    :class:`ServerDeleteIncompleteError`, which is that failed delete's own
    error. The edge maps it to 409 ``deletion_incomplete``.
    """


class WorkingSetTornError(ServerError):
    """A Worker holds the server's working set known to be torn.

    The set may hold the only copy of the world, so that Worker neither launches
    it nor hydrates over it, and a start placed on another Worker would boot the
    store's copy and leave the set behind. So every start path refuses the
    server before it places anything, until a platform admin has recovered the
    set and cleared the mark (STORAGE.md Section 4.7): when it first reads the
    row, before it writes anything, or, for a mark written since, at the flip.
    A start refused at the flip may already have written
    ``eula.txt`` (one that accepts the EULA), the owed player-group files and
    the JAR its ensure pooled. The edge maps it to 409 ``working_set_torn``,
    the reason the Worker's own refusal answers.
    """


class EulaNotAcceptedError(ServerError):
    """The server's eula.txt is missing, or the server would not read it as accepted.

    Starting without EULA acceptance would crash the Minecraft process
    immediately. The edge maps this to 409 ``eula_not_accepted`` so the UI
    can offer an inline acceptance dialog and retry with ``accept_eula=true``.
    """


class NoEligibleWorkerError(ServerError):
    """Placement found no Worker that can host the server (FR-WRK-3).

    ``worker_state`` says why: no Worker takes placements, every one that does is at
    its server cap, or none has the memory the server declares. A condition of the
    fleet rather than a client-state conflict, so the edge maps this to 503
    ``no_eligible_worker``. Waiting clears it only when a Worker is about to connect:
    a server may declare more memory than any Worker has.
    """

    def __init__(self, server_id: str, *, worker_state: NoWorkerState) -> None:
        super().__init__(server_id)
        self.worker_state = worker_state


class PinnedWorkerUnavailableError(ServerError):
    """The Worker the server is pinned to cannot take it.

    A pinned server is placed only on that Worker, so the start fails at
    placement, with no Worker reserved or assigned and nothing dispatched. The
    working-set writes made before placement stand, as for any start that fails
    there: an accepted ``eula.txt`` and the owed player-group files. The
    reconciler's placement of a pinned orphan counts it as a failure.
    ``worker_state`` says why. The edge maps it to 409
    ``pinned_worker_unavailable``: no retry clears it while the Worker stays as
    it is, and a platform admin may change the pin.
    """

    def __init__(self, server_id: str, *, worker_state: PinnedWorkerState) -> None:
        super().__init__(server_id)
        self.worker_state = worker_state


class ServerNotRunningError(ServerError):
    """An RCON/console command targeted a server that is not observed running.

    Forwarding a console line is only meaningful for a live server
    (CONTROL_PLANE.md Section 7 ``INVALID_STATE``); the edge maps this to 409.
    """


class CommandDispatchError(ServerError):
    """A command to the Worker failed, or a console line was not sent.

    The dispatch of a lifecycle, console, snapshot or file command returned a failure
    (CONTROL_PLANE.md Section 7), or a stored console line is over the length limit. The
    edge maps this to 409, but the lifecycle, console and backup-create routes answer
    503 when ``reason`` is ``worker_unavailable``.

    ``reason`` optionally names a sanitized failure category (e.g.
    ``"port_conflict"``, ``"image_missing"``) those routes render as the body's reason
    instead of the generic ``command_failed``; the file routes always answer
    ``command_failed``. It stays ``None`` for ordinary dispatch failures. The raw Worker
    message is never the reason: it can leak Worker host paths, so it is logged, not
    returned.

    ``status`` is the outcome's status, for a caller inside the API that acts on
    the refusal itself rather than on what the edge renders: the reconciler does
    not count an ``EXPIRED`` start toward its backoff. It is never
    rendered.
    """

    def __init__(
        self,
        message: str = "",
        *,
        reason: str | None = None,
        status: CommandStatus | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status


class FinalSnapshotRefusedError(ServerError):
    """The Worker refused a stop's final snapshot ``BUSY`` or ``UNAVAILABLE``.

    The server keeps its Worker and records the refusal in
    ``final_snapshot_refusal``, so nothing places it elsewhere or writes its
    files while the snapshot is still owed. The reconciler retries the snapshot. A
    convergence of a stopped intent (the reconciler's, or an operator's stop of a held
    server) raises this; the stop that set the intent answers with the server stopped
    and held instead.

    ``status`` is the refusal's code: the reconciler backs its retries off on
    ``UNAVAILABLE`` and not on ``BUSY``. The edge maps this to 409
    ``final_snapshot_refused``.
    """

    def __init__(self, message: str = "", *, status: CommandStatus) -> None:
        super().__init__(message)
        self.status = status


class WorkerNotYetReconnectedError(ServerError):
    """A stop would release a server from a Worker that may still re-register.

    An operator stop of a stopped intent whose Worker is not connected releases
    the server at once, without the final snapshot. Until a grace has passed
    since this process's control-plane listener started, a Worker that has not
    registered with it may only not have yet, and may come back with the
    instance alive, so the stop releases nothing and raises this instead.
    ``retry_after_seconds`` is the time left until that grace ends. The
    edge maps this to 503 ``worker_not_yet_reconnected`` with ``Retry-After``.
    """

    def __init__(self, message: str = "", *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class ServerFileNotFoundError(ServerError):
    """A file/version operation targeted a path or version that does not exist.

    Raised on the at-rest path (Storage ``NotFoundError``) and the running path
    (Worker ``SERVER_NOT_FOUND``). The edge maps this to 404, with the same
    no-existence-signal posture as a missing server.
    """


class InvalidFilePathError(ServerError):
    """A file path was rejected as traversal-unsafe (FR-FILE-4).

    Raised on the at-rest path (Storage ``PathTraversalError``) and the running
    path (Worker ``FILE_ACCESS_DENIED``): an absolute path, a ``..`` component, or
    a symlink escape. The edge maps this to 422; the rejection is explicit, never
    a silent clamp.

    ``reason`` names the 422 problem reason the edge renders. It
    defaults to ``"invalid_path"`` (a genuine path-syntax rejection). The running
    path refines it from the Worker's :class:`FileAccessReason` so a non-path
    denial surfaces honestly: ``"is_a_directory"`` (read/edit of a directory),
    ``"not_a_directory"`` (list of a file), or ``"symlink_refused"`` (a refused
    symlink). The at-rest path shares that last one: Storage refuses a path with a
    symlink at any component, so one browser click gets the same
    reason — and the same sentence — whether the server is at rest or running. A
    mutation whose DESTINATION has a component past 255 bytes carries
    ``"name_too_long"`` on either backend, and one the
    member-name rule refuses otherwise ``"path_too_deep"`` or ``"path_too_long"``,
    or ``"invalid_name_character"`` for a character no uploaded file's name may
    carry; an over-long SOURCE is a 404 miss instead, and
    a non-directory blocking the path is :class:`FileAlreadyExistsError` (409). A
    mutation that would leave a DIRECTORY at the root ``server.properties`` path
    carries ``"platform_managed_path"``: a make-dir or directory rename naming it,
    a write / upload / file rename landing UNDER it, whose missing
    parents every write door creates, and an archive member that
    would publish it as a whole working set — a server import or a backup upload.
    The platform-managed-key guard compares bytes and a directory
    has none, so the path itself is refused. A mutation whose destination is, or
    lies under, a root name starting ``.mcsd_generation`` — the Worker's
    generation marker — carries ``"reserved_name"`` on the same doors,
    and so does a files-API mutation whose destination has a component
    named exactly ``.dir``, the object store's directory marker.
    The oversized case is not carried
    here — it is raised as :class:`FileTooLargeError` (413) instead.
    """

    def __init__(self, message: str = "", *, reason: str = "invalid_path") -> None:
        super().__init__(message)
        self.reason = reason


class FileIsADirectoryError(InvalidFilePathError):
    """An at-rest write's target names a directory.

    The Storage ``PathIsADirectoryError``. A subclass, so the file routes still
    answer it 422 ``invalid_path``; a start that regenerates a player-group file
    tells it apart (:class:`LaunchFileIsADirectoryError`).
    """


class PlatformManagedKeyError(ServerError):
    """A write would change a platform-managed ``server.properties`` key.

    The platform owns a fixed set of keys in that file
    (:data:`~mc_server_dashboard_api.servers.domain.server_properties.PLATFORM_MANAGED_KEYS`):
    ``server-port`` tracks the DB ``game_port``, the RCON triple is how the control
    plane reaches the server, and the resource-pack keys come from the assignment
    row. A create and a settings edit refuse a config that names one; the
    files API refuses the same values by a different route, so a
    hand edit through the file browser cannot set ``rcon.password`` or move the
    bind port behind the DB's back.

    A settings edit and a resource-pack assign or unassign raise it too, for the
    file they would leave: where a Java the server may run
    on would read a key they set or clear otherwise than they wrote it, or would
    read another managed key otherwise than before.

    ``key`` names the first offending key so the edge can say which one is off
    limits; the edge maps this to 422 ``platform_managed_key`` carrying it.
    """

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


class InvalidVersionIdError(ServerError):
    """A version id was malformed (outside the retained-version id charset).

    Raised at the at-rest seam when a client-supplied ``version_id`` does not
    match the storage ``VersionId`` charset (``[a-zA-Z0-9_-]``): the rollback and
    version-preview routes carry the raw id straight to the seam, so a bad id is a
    client error, not an internal fault. The edge maps this to 422
    ``invalid_version_id`` (distinct from the path-syntax ``invalid_path``).
    """


class FileTooLargeError(ServerError):
    """A file, an upload or an archive is past its size cap.

    File access rides the control plane for small, interactive edits (ARCHITECTURE.md
    Section 7.2), so a read or a write there is bounded to a few MiB. Each upload,
    download from a catalog and archive has a cap of its own, and so has a
    ``server.properties``. The edge maps this to 413.
    """


class ArchiveTooLargeError(FileTooLargeError):
    """An archive holds more entries, or unpacks to more bytes, than its door takes.

    The archive's own size can be far under the upload's cap, so the files upload's
    extract maps this to 413 ``archive_too_large``, apart from the upload's own
    ``file_too_large``. The other doors answer it as any :class:`FileTooLargeError`.
    """


class UnreadableArchiveError(ServerError):
    """An uploaded archive does not read back as the zip / tar.gz it names.

    The archive reader itself failed: the body is truncated, is not an archive at
    all, or carries damaged compressed data, an encrypted member or a compression
    method the reader does not support. That is a verdict about the upload, unlike
    a readable archive whose member is refused (:class:`InvalidFilePathError`) or
    whose size breaches a cap (:class:`FileTooLargeError`), and resending the same
    bytes cannot succeed. The edge maps this to 422 ``invalid_archive``, the reason
    a backup upload gives a body that does not read as its archive.

    ``refusal``, when set, names the refusal for the edge to render as the
    problem's ``detail``, built from fixed text only: a walk over the reader's
    header limits, or a gzip stream over its member cap.
    """

    def __init__(self, message: str = "", *, refusal: str | None = None) -> None:
        super().__init__(message)
        self.refusal = refusal


class UnnamableImportMemberError(ServerError):
    """A server-import member whose name no write to a working set can name.

    The archive reads, but the path rule every working-set name is built under
    refuses a member's name: a component carries a C0 control character or DEL.
    Or the name names the working-set root, ``.`` say, which no write may name.
    Or it is below a path another member is the file at, ``a/b``
    beside ``a``, where no working set can hold both. The import
    refuses it in its dry run, before the server row
    is created, rather than in the publish after it. That is a verdict about the
    archive's contents, so the edge maps this to 422 ``invalid_archive``, the
    reason the backup upload gives a member it refuses. An absolute or ``..``
    member stays the extraction's own :class:`InvalidFilePathError`
    (``invalid_path``).
    """


class UploadBusyError(ServerError):
    """Every slot of an upload admission is taken.

    The backup upload, the files upload's extract, the server import and the creation
    from a modpack validate their archives on one small pool of their own, and admit
    only a few archive uploads at a time between them. The plugin upload and the
    resource-pack upload read their zips on that pool too, and admit only a few at a
    time between them, apart from those. One past either limit is refused before its
    body is read, with nothing stored, written, installed or created. That says nothing
    about the upload, so the edge maps this to 503 ``upload_busy``: the same request is
    worth sending again once an upload ahead of it ends. No ``Retry-After`` rides along:
    a validation takes from milliseconds to minutes, so nothing knows when a slot frees.
    """


class InsufficientStorageError(ServerError):
    """The API's temporary directory filled while an import, a files upload's extract
    or a creation from a modpack wrote the archive's members there, or the pack's
    downloads, or while a resource-pack upload wrote a nested or repacked pack.

    The disk or its quota is full (``ENOSPC`` or ``EDQUOT``), before a server, a server
    file or a resource pack is stored. A jar that a modpack creation had already
    downloaded stays in the plugin cache, for its GC. An operator frees space, and the
    same request then succeeds. The use case logs a WARNING naming the errno and
    the directory; the edge maps this to 507 ``insufficient_storage``.
    """


class FileAlreadyExistsError(ServerError):
    """A rename targeted a destination path that already exists.

    Rename refuses to clobber an existing destination (file or directory): the
    caller must delete it first if that is the intent, so a typo cannot silently
    overwrite data. The edge maps this to 409.
    """


class PluginJarNameTakenError(FileAlreadyExistsError):
    """Something that is not a plugin's jar has the name the jar is put at.

    A file, a folder or a symlink, the same 409
    ``destination_exists`` at the edge. It stands in the way of that one jar
    only, so a dependency apply records the dep as failed and goes on, where a
    content directory that is a regular file, in the way of every jar, ends it.
    """


class ServerFilesUnsettledError(ServerError):
    """A file operation hit a server that is neither at rest nor running.

    The state-branching policy (REQUIREMENTS.md Section 6.9) routes a *stopped* server
    to Storage and a *running* server to its Worker; a server that is starting,
    stopping, restarting, crashed under a running intent, or otherwise in neither state
    has no well-defined target. An operation that works at rest only refuses a running
    server with it too. The edge maps this to 409.
    """


class ServerFileStorageUnavailableError(ServerError):
    """A working-set file operation failed because the store was unavailable.

    The ``FileStore`` seam's translation of the storage ``StorageUnavailableError``,
    mirroring :class:`BackupStorageUnavailableError`: a transient backend fault (a
    transport failure or a backend 5xx), not a missing path and not a refused one.
    Translating it at the seam keeps the storage type out of the servers layer.

    Every file route and every plugin route answers it 503
    ``storage_unavailable``, because repeating the request converges.
    A read leaves nothing. A repeated file write, upload, make-dir or
    rollback finishes the change, and so does a repeated plugin change, since it
    reads the working set back and takes back what did not land,
    and a removal deletes its jar before its row. A file delete or rename
    interrupted after its mutation answers a repeat with a 404 or a 409 that
    shows what stands.
    """


class FileOriginNotRecordedError(ServerError):
    """A running edit landed, but recording who made it hit a store outage.

    The Worker applied the edit; only the user on the version it replaced was not
    written, so that version lists with no origin. The write route answers 503
    ``storage_unavailable``, as for any store outage, and audits the edit as made.
    A repeat is safe, but records no user: its retain finds that version unchanged.
    """


class ContentDirProtectedError(ServerError):
    """A Files API operation targeted the content directory or a managed jar.

    The content directory (``mods/`` for Fabric/Forge/NeoForge, ``plugins/`` for
    Paper) itself, and each top-level ``*.jar`` / ``*.jar.disabled`` in it (any case),
    are managed exclusively by the Plugin API; writes, deletes, renames, and
    uploads of them through the Files API are rejected to prevent DB/FS
    divergence. A path below such a name, at any depth, is
    rejected too: it could only make or touch a folder at a jar's name.
    Every other entry under the content directory is user data.
    The edge maps this to 409 ``content_dir_protected``.
    """


class BackupNotFoundError(ServerError):
    """A backup operation targeted a backup that does not exist for the server.

    Raised by restore/delete when the backup id is unknown or belongs to a server
    outside the path community: reported as not-found so no cross-community
    existence signal leaks (FR-COMM-3), the same posture as a missing server. The
    edge maps this to 404.
    """


class InvalidRetentionPolicyError(ServerError):
    """A backup retention policy failed its validation rules.

    A policy is **either** keep-N (``keep_last >= 1``) **or** tiered
    (``daily`` / ``weekly`` / ``monthly`` each >= 0, at least one > 0) — never
    both, never neither. Raised on construction from API fields and on parsing
    a persisted JSON shape. The edge maps this to 422.
    """


class RetentionAlreadySetError(ServerError):
    """A set-only-if-unset retention write found a policy already set.

    The write asked to set the policy only while the server has none, and one
    was set since the caller read the server, such as from another session.
    Nothing is written and no prune starts. The edge maps this to 409
    ``retention_already_set``.
    """


class BackupUnsettledError(ServerError):
    """A create-backup hit a server that is neither at rest nor running.

    The policy (REQUIREMENTS.md Section 6.9) archives a *stopped* server directly from
    Storage and a *running* server via save-all -> snapshot -> archive; a server that is
    starting, stopping, restarting, crashed under a running intent, or otherwise in
    neither state has no well-defined source. The edge maps this to 409.
    """


class BackupUnchangedError(ServerError):
    """A scheduled backup found nothing changed since the previous one.

    The server is at rest and the store is at the generation of its newest
    scheduled backup, so a new archive would hold the same bytes. Only a scheduled
    create raises it, before it writes anything; the schedule runner records the
    occurrence as skipped ``unchanged``. No HTTP route raises it.
    """


class BackupStorageLowError(ServerError):
    """A scheduled backup found the store's filesystem low on space.

    The last capacity reading is below the refuse threshold, so the backup writes
    no archive, which keeps headroom for snapshots and compaction. Only a
    scheduled create raises it, before it writes anything; the schedule runner
    records the occurrence as skipped ``storage low``. No HTTP route raises it.
    """


class BackupCorruptError(ServerError):
    """A create-backup hit a structurally corrupt working set.

    The authoritative-create integrity gate walks the working set for
    structurally corrupt ``.mca`` region files before archiving it; a crash during a
    chunk save can truncate a region. Fail-closed: a known-corrupt world is
    never archived, so the create is refused and no archive is written. The seam
    translation of the storage ``IntegrityCheckError``; the edge maps it to 500
    (the data is corrupt on the server, not a client error) and audits the refusal.

    ``corrupt_count`` is the number of corrupt region files, carried through so the
    edge can log/audit *why* without the storage type leaking across the seam.
    """

    def __init__(self, identifier: str, *, corrupt_count: int) -> None:
        super().__init__(identifier)
        self.corrupt_count = corrupt_count


class BackupTooLargeError(ServerError):
    """A create-backup hit a working set too large to archive.

    The seam translation of the storage ``ArchiveTooLargeError`` at create:
    restore counts every byte of an archive's decompressed stream toward its
    decompressed-size cap, as the upload gate does, so Storage writes no backup
    whose stream would be past it, which could be neither restored nor uploaded
    again. Nor one of more members than the upload gate's entry cap, which could
    not be uploaded again. Nothing is written. The edge maps it to
    409 ``working_set_too_large``:
    the working set's own size refuses the create, and the same request succeeds
    once it is smaller.
    """


class BackupUnreadableError(ServerError):
    """A backup's stored archive could not be read back in full.

    The seam translation of the storage ``ArchiveUnreadableError``: the sweep's
    readability probe streamed the stored archive end to end and the store could not
    reproduce it — the body stopped short of its declared length, or the gzip stream
    never reached a trailer that matches its payload. The same read path backs
    restore, so such a backup is unrestorable; the sweep marks it ``UNREADABLE``.
    The restore use case raises it too, for a backup already
    recorded ``UNREADABLE`` — refused before any read, ``force`` or not — and for
    one whose archive the restore itself fails to read back or
    finds holding a member the store will not extract or
    inflating past the decompressed-size cap, or finds missing from
    the store.

    Distinct from :class:`BackupCorruptError` (the archived *world* is structurally
    corrupt — the bytes are all there, the contents are bad) and from
    :class:`BackupStorageUnavailableError` (the store could not serve the request at
    all, which is a transient condition and no verdict about the archive).

    ``why`` is what the store said was wrong with the archive, when a read just
    found it: the bytes that do not read, the member it will not extract and why,
    the cap, or that the archive is missing. The sweep and the restore log it, so
    an operator can tell the cases apart; no answer carries it. It
    is ``None`` for a backup already recorded ``UNREADABLE``.

    ``refusal`` is the cause the restore's answer names, as its problem
    ``detail``, fixed text for the user: a root ``server.properties`` past
    4 MiB, which a backup the platform writes holds when its working set did,
    and one the platform keys would take past it, at the
    restore or at the server's next start (:class:`RestoredPropertiesTooLargeError`).
    ``None`` for any other.
    """

    def __init__(
        self, storage_ref: str, *, why: str | None = None, refusal: str | None = None
    ) -> None:
        super().__init__(storage_ref)
        self.why = why
        self.refusal = refusal


class RestoredPropertiesTooLargeError(BackupUnreadableError):
    """A restore would leave a root ``server.properties`` past 4 MiB.

    The backup's own file is at most 4 MiB, but the platform keys the restore
    re-applies (this server's port, its RCON keys and its resource pack), or
    the port, RCON and resource-pack lines the server's next start writes
    before and after its other lines, with a fresh RCON password, would
    take it past 4 MiB, the most the Worker
    reads and writes at start. The restore refuses
    it before anything is published, with the answer and the ``refusal`` an
    unreadable backup's past-4-MiB file gets. Unlike that one, it is not marked
    ``UNREADABLE``: the cause is this server's keys as much as the archive, and
    the integrity sweep, which reads the archive alone, would revise the mark.
    """


class BackupStorageUnavailableError(ServerError):
    """A backup operation failed because the storage backend was unavailable.

    The seam translation of the storage ``ObjectStoreUnavailableError``: the object
    store surfaced a transport failure or a backend service error (e.g. a SeaweedFS HTTP
    500 ``InternalError`` on ``UploadPart``) that is not one of the modelled outcomes.
    Translating it at the servers/storage seam keeps the raw storage type from crossing
    back into the servers layer. The condition is a transient backend fault, distinct
    from a corrupt working set (:class:`BackupCorruptError`), so the edge maps it to 503
    ``storage_unavailable`` — the same treatment
    :class:`~.control_plane.WorkerUnavailableError` gets. That tells a client the
    request is worth retrying unchanged and keeps a genuine 500 meaningful in
    monitoring. No ``Retry-After`` rides along: nothing in the request path knows when
    the store recovers.
    """


class InvalidBackupArchiveError(ServerError):
    """An uploaded backup archive was not a ``tar.gz`` restore can take.

    The upload validates the archive BEFORE storing it: it must open as a gzip tar
    and every member must pass the member rule restore applies
    (:func:`~mc_server_dashboard_api.archive_member.unrestorable_reason`): a
    regular file or directory at a relative, canonical name, so no absolute path,
    no ``..``, no empty or ``.`` segment and no device, symlink or hardlink member.
    A body that does not open as a tar.gz, or that carries such a member, is
    rejected here so it never lands in the store. The message names the refusal
    (the member's name and the reason) and is built only from the upload itself,
    so the edge returns it as the 422 ``detail``. A long member name
    is truncated with a marker so the message stays bounded.
    """


class InvalidExportMetadataError(ServerError):
    """A server-import archive carried a malformed ``export_metadata.json``.

    The import reads the descriptor from the uploaded zip and
    validates its ``format`` version and required fields before creating anything.
    An oversized metadata member, malformed JSON, an unsupported format version, or a
    missing field is rejected; the edge maps this to 422. An archive with no descriptor
    is a foreign one, which the import reads by the request's fields
    (:class:`ImportSourceError`). A body or member the zip reader cannot read is
    :class:`UnreadableArchiveError` instead. The ``server_type`` / ``mc_version``
    themselves are validated downstream by the shared create path (the version
    validator), which yields its own distinct 422 reasons.
    """


class ImportSourceError(ServerError):
    """An import whose archive and request do not say what to import.

    ``reason`` is the 422 problem reason the edge renders:
    ``descriptor_present`` for an archive that carries ``export_metadata.json``
    sent with a ``server_type`` or an ``mc_version``, which the descriptor
    names itself; ``missing_server_type`` and ``missing_mc_version`` for an
    archive without one sent without that field, which could not be detected
    from the archive either; and
    ``unrecognized_archive_layout`` for an archive without one that holds
    neither a server folder nor a world. The import refuses each before the
    server row is created.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidModpackIndexError(ServerError):
    """A ``.mrpack``'s ``modrinth.index.json`` is missing or not the format's.

    No index at the archive's root, an index that is not JSON, a
    ``formatVersion`` other than ``1``, a ``game`` other than ``minecraft``, no
    ``minecraft`` dependency, or a file entry without a path, a SHA-512, a size
    or a download URL, or two entries with one path. The creation refuses it
    before the server row is created. The edge maps this to 422
    ``invalid_modpack_index``.
    """


class UnsupportedModpackLoaderError(ServerError):
    """A ``.mrpack`` is not for exactly one of Fabric and Forge.

    ``loaders`` are the dependency ids of the pack's index other than
    ``minecraft``, sorted, so the message can name them: none, two, or one other
    than ``fabric-loader`` and ``forge``. The edge maps this to 422
    ``unsupported_modpack_loader``.
    """

    def __init__(self, loaders: list[str]) -> None:
        super().__init__(", ".join(loaders))
        self.loaders = loaders


class ModpackHostNotAllowedError(ServerError):
    """A ``.mrpack`` file has no HTTPS download URL on an allowed host.

    ``host`` is the host of the file's first URL, ``""`` when it names none.
    Refused before any download. The edge maps this to 422
    ``modpack_host_not_allowed``.
    """

    def __init__(self, host: str) -> None:
        super().__init__(host)
        self.host = host


class ModpackTooLargeError(ServerError):
    """A ``.mrpack`` asks for more than a creation fetches.

    Its index is over its size cap, it lists more files than the cap, or its
    files are, or download to, more bytes than the cap. The edge maps this to
    413 ``modpack_too_large``.
    """


class ExportMetadataTooLargeError(ServerError):
    """The server's export descriptor would pass the cap the import reads.

    Its plugin entries have given up every manifest field the export may leave
    out, and the descriptor is still past the 2 MiB the import reads, so the
    import would refuse the archive. The export refuses it instead,
    before it streams anything, and so does its download grant's pre-flight. An export
    never drops plugin rows to fit. The edge maps it to 409
    ``export_metadata_too_large``.
    """


class ExportTooManyFilesError(ServerError):
    """The server's export would hold more members than the import reads.

    The import reads at most 10,000 members, its ``export_metadata.json``
    among them, so the export of more than 9,999 files would be refused at
    import. The export refuses it instead, before it streams
    anything, and so does its download grant's pre-flight. The edge maps it to
    409 ``export_too_many_files``.
    """


class ExportTooLargeError(ServerError):
    """The server's export would decompress to more bytes than the import reads.

    The import reads members that decompress to at most 8 GiB, its
    ``export_metadata.json`` among them, so the export of files that take more
    than 8 GiB less the descriptor would be refused at import.
    The export refuses it instead, before it streams anything, and so does its
    download grant's pre-flight. The edge maps it to 409 ``export_too_large``.
    """


class ExportTooManySchedulesError(ServerError):
    """The server has more schedules than the import re-creates.

    The import reads at most 1,000 schedule entries from the descriptor, so the
    export of a server with more would be refused at import. The
    export refuses it instead, before it streams anything, and so does its
    download grant's pre-flight. The edge maps it to 409
    ``export_too_many_schedules``.
    """


class InvalidGroupNameError(ServerError):
    """A player-group name failed its validation rules (e.g. blank)."""


class InvalidGroupKindError(ServerError):
    """The group ``kind`` is outside the supported set (op / whitelist).

    The edge maps this to 422.
    """


class InvalidPlayerError(ServerError):
    """A player entry was invalid (e.g. blank username).

    The edge maps this to 422.
    """


class GroupNotFoundError(ServerError):
    """A group operation targeted a group that does not exist in the community.

    Raised when the group id is unknown or belongs to a *different* community
    (cross-community access): reported as not-found so no cross-community existence
    signal leaks (FR-COMM-3), the same posture as a missing server. The edge maps
    this to 404.
    """


class GroupNameAlreadyExistsError(ServerError):
    """Create/rename hit the per-community, per-kind group name uniqueness rule.

    A group name is unique within ``(community_id, kind)``. The edge maps this to
    409.
    """


class GroupAttachmentNotFoundError(ServerError):
    """A detach targeted a group/server pair that is not attached.

    The edge maps this to 404.
    """


class PlayerNotFoundError(ServerError):
    """No Java Edition account has the looked-up username.

    The edge maps this to 404 ``player_not_found``.
    """


class PlayerLookupFailedError(ServerError):
    """The player directory could not answer a username lookup.

    Any answer from Mojang but a profile or "no such name": another status, a
    transport error, an SSRF refusal, or a body too large or malformed to read.
    The edge maps this to 502 ``player_lookup_failed``, as a catalog upstream
    failure is 502 ``catalog_upstream_failed``.
    """


class CommunityNotFoundError(ServerError):
    """A servers-context write named a community that is no longer there.

    The community itself is owned by the community context; this is the servers
    context's own name for "the parent community vanished mid-write", raised when
    a row's foreign key to ``community`` is violated because a racer deleted it
    after the request's authorization gate read the caller's membership. The edge
    maps this to the same 404 that gate raises for a community that is gone, so
    the racer gets the answer it would have got a moment earlier.

    Both of the context's rows that carry a community FK raise it: the group
    create's ``player_group`` INSERT and the server create's ``server``
    INSERT (reached by import as well as create, which compose the same use case).
    """


class InvalidSlugError(ServerError):
    """A slug failed DNS-label format or reserved-word check.

    A slug must match ``^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$`` and must not be
    a reserved operational hostname (``www``, ``api``, ``relay``, …). The edge maps
    this to 422.
    """


class SlugAlreadyTakenError(ServerError):
    """A slug rename hit the deployment-wide uniqueness constraint.

    Slugs are unique across all servers (not community-scoped): a slug already held
    by another server is a conflict. The edge maps this to 409.
    """


class SlugExhaustedError(ServerError):
    """Auto-generation could not find a unique slug in the retry budget.

    This is a transient capacity condition (extremely unlikely in practice); the
    edge maps it to 503 so the caller can retry without a client-side code change.
    """


class PluginNotFoundError(ServerError):
    """A plugin operation targeted a plugin that does not exist for the server.

    Raised when the plugin id is unknown or belongs to a different server;
    reported as not-found so no cross-server existence signal leaks. The edge
    maps this to 404.
    """


class UnsupportedPluginServerTypeError(ServerError):
    """The server type does not support plugin/mod content management.

    Vanilla has no managed content directory; the edge maps this to 422
    ``unsupported_server_type``.
    """


class InvalidModJarError(ServerError):
    """A jar's bytes could not be read as a bounded zip.

    Raised by the manifest parser when the bytes are not a readable zip, carry
    too many entries, or decompress past the size cap (a decompression bomb). A
    readable jar with no recognized manifest is *not* an error -- the parser
    returns empty metadata so the install still proceeds (the loader is known
    from the server type regardless of the manifest).
    """


class PluginAlreadyExistsError(ServerError):
    """A plugin install hit the per-server rel_path uniqueness constraint.

    The edge maps this to 409 ``plugin_already_exists``.
    """


class InvalidPluginSideError(ServerError):
    """A side override requested a value outside server/client/both.

    The edge maps this to 422 ``invalid_side``.
    """


class PluginReconcileIncompleteError(ServerError):
    """A restore published, but its plugin rows could not be reconciled.

    The restored plugin content directory could not be listed — a store outage, a
    permission or I/O error, anything other than the typed "no such directory" —
    so there is no evidence of which jars the restored working set holds. The rows
    are left exactly as they were rather than deleted as orphans on the strength
    of a read that never happened; they may now describe the pre-restore working
    set. The edge maps this to 503 ``plugin_reconcile_incomplete``: the
    reconciliation is idempotent, so re-running the restore completes it.

    A listed jar whose read fails the same way leaves the reconciliation just as
    partial.
    """


class BackupRestorePartiallyPublishedError(ServerError):
    """The store published a restored backup, then failed inside the restore.

    The seam translation of the storage ``RestorePartiallyPublishedError``: the
    restored working set is live, but the store's restore call did not complete.
    ``corrupt_count`` is the published backup's corrupt region count (``0`` when
    healthy), as a successful restore returns it. ``cause`` is the store's failure,
    already translated (:class:`BackupStorageUnavailableError` for an outage). The
    restore use case raises it on as :class:`BackupRestoreIncompleteError`.
    """

    def __init__(
        self, storage_ref: str, *, cause: Exception, corrupt_count: int
    ) -> None:
        super().__init__(storage_ref)
        self.cause = cause
        self.corrupt_count = corrupt_count


class BackupRestorePublicationUnknownError(BackupRestorePartiallyPublishedError):
    """The store may have published a restored backup.

    The seam translation of the storage ``RestorePublicationUnknownError``: the
    store's pointer write failed and no read could confirm whether it landed. A
    subclass, because the restore use case handles it exactly as a publication;
    the edge answers it with its own reason, since the backup may not be live.
    """


class BackupRestoreIncompleteError(ServerError):
    """A restore published its backup, then a step after the publish failed.

    The published working set stands whatever failed after it, so the restore's
    audit identity must survive the failure: ``forced_corrupt_count`` is the
    corrupt region count of a forced corrupt backup that was published (``0`` for
    a healthy one), so the edge records ``backup:force_restore`` rather than a
    routine ``backup:restore``. ``cause`` is the failed step's own error, which
    decides the response: the edge maps the causes it knows, a store or database
    outage among them, and anything else stays an unmapped 500.
    ``publication_unknown`` says the store could not confirm that it published
    (:class:`BackupRestorePublicationUnknownError`), so the backup may not be live
    whichever step failed after it: the edge answers that before any cause.
    """

    def __init__(
        self,
        server_id: str,
        *,
        cause: Exception,
        forced_corrupt_count: int,
        publication_unknown: bool = False,
    ) -> None:
        super().__init__(server_id)
        self.cause = cause
        self.forced_corrupt_count = forced_corrupt_count
        self.publication_unknown = publication_unknown


class PluginCacheBlobNotFoundError(ServerError):
    """A cached jar blob is absent from the content-addressed cache.

    Raised at the ``PluginCacheStore`` seam when ``open`` hits a missing content
    key, so the storage ``NotFoundError`` never crosses into the servers layer
    (mirroring ``backup_store.py`` and ``resource_pack_store.py``). The catalog
    resolver catches it and falls back to downloading the jar -- the cache is an
    optimisation there. Every other caller opens a blob a plugin
    row still references, where a miss is a storage-consistency fault (a GC race
    or an external deletion) with no local recovery. The edge answers 409
    ``plugin_jar_missing`` for it on enable / disable / side change, which read the jar
    to reconcile the working set only after the new state is committed: that state
    stands, the working set holds no file for the plugin, and a repeat is a no-op.
    Removing the plugin and installing it again is the recovery. The client-modpack
    downloads raise :class:`PluginJarsMissingError` instead.
    """


class PluginJarsMissingError(ServerError):
    """The cache lacks jars that a client-modpack download holds.

    ``plugins`` are the rows whose jars are missing. The edge answers 409
    ``plugin_jar_missing`` naming them: a download looks for every jar before its
    headers and changes nothing. Removing each plugin and installing it again restores
    its jar.
    """

    def __init__(self, plugins: list[ServerPlugin]) -> None:
        super().__init__(", ".join(str(plugin.id.value) for plugin in plugins))
        self.plugins = plugins


class PluginCacheStorageUnavailableError(ServerError):
    """A plugin-cache blob operation failed because the store was unavailable.

    The ``PluginCacheStore`` seam's translation of the storage
    ``ObjectStoreUnavailableError``, mirroring
    :class:`ResourcePackStorageUnavailableError`. Distinct from
    :class:`PluginCacheBlobNotFoundError`: the blob may well be there, so the
    catalog resolver must not read this as the cache miss it downloads around.

    The edge answers 503 ``storage_unavailable`` where the cache is reached before
    anything is committed -- an upload or catalog install or update resolving its
    jar, as each dependency a resolve apply installs does, and a client-modpack download
    beginning its stream -- since the cache is content-addressed and repeating the
    request stores or reads the same key. It answers the same where the cache is read
    after a plugin row has been committed (an enable, a disable or a side change
    materializing the jar), since that read runs inside the step that takes the row back
    when it fails.
    """


class PluginCacheStorageUnreachableError(PluginCacheStorageUnavailableError):
    """A plugin-cache delete got no answer from the store at all.

    The seam's translation of the storage ``ObjectStoreUnreachableError``, raised by
    ``PluginCacheStore.delete``. The plugin-cache GC ends its pass on it, since every
    later delete would wait out the same timeouts; on the wider type it skips the
    one blob and goes on. A subclass, so every handler of the wider type still
    catches it.
    """


class CatalogUpstreamFailedError(ServerError):
    """A content catalog request failed: refused before dispatch, or answered badly.

    Two families of condition reach this one error:

    - The upstream leg failed -- transport error, non-2xx status, redirect loop,
      oversized or unparseable body, unexpected payload shape (see
      :func:`wrap_shape_errors`).
    - Our own SSRF guard refused to dispatch the request at all -- non-HTTPS
      download URL, host outside the allowlist, or a blocked IP after pinning
      (``servers/adapters/catalog_ssrf.py``).

    The edge maps this to **502** ``catalog_upstream_failed``. The reason is *not*
    ``catalog_unavailable``: that one is the version catalog going dark with no
    last-good cache to fall back on, a 503
    (:class:`mc_server_dashboard_api.versions.domain.errors.CatalogUnavailableError`
    and :class:`~.version_validator.CatalogUnavailableError`).
    So a client tells the two apart from the reason alone.
    """


@contextmanager
def wrap_shape_errors(source_name: str) -> Iterator[None]:
    """Wrap parse-level exceptions from malformed upstream payloads.

    Catches ``AttributeError``, ``KeyError``, ``TypeError``, and ``IndexError``
    raised while destructuring a catalog response and re-raises them as
    :class:`CatalogUpstreamFailedError`. A ``CatalogUpstreamFailedError`` already in
    flight is passed through unchanged.
    """

    try:
        yield
    except CatalogUpstreamFailedError:
        raise
    except (AttributeError, KeyError, TypeError, IndexError) as exc:
        raise CatalogUpstreamFailedError(f"unexpected response shape: {exc}") from exc


class CatalogProjectNotFoundError(ServerError):
    """Project/version not found on the catalog.

    The edge maps this to 404 ``catalog_project_not_found``.
    """


class CatalogChecksumMismatchError(ServerError):
    """A catalog file does not match the hash the catalog published, or has none.

    The edge maps this to 502 ``checksum_mismatch``.
    """


class InvalidResourcePackError(ServerError):
    """The uploaded zip is not a valid Minecraft resource pack.

    Raised when the zip cannot be normalized into a valid resource pack: not a
    zip, a zip that does not read back, a member compressed in a method the game
    does not read, no ``pack.mcmeta``, a ``pack.mcmeta`` over 1 MiB, invalid
    ``pack.mcmeta`` content, ambiguous structure, zip bomb, or path traversal.
    The edge maps this to 422 ``invalid_resource_pack``.
    """


class ResourcePackNotFoundError(ServerError):
    """A resource pack operation targeted a pack that does not exist.

    Raised by get/delete when the pack id is unknown. The edge maps this to 404.
    """


class ResourcePackStorageUnavailableError(ServerError):
    """A resource pack blob could not be served because the store was down.

    The seam translation of the storage ``ObjectStoreUnavailableError`` for the
    resource pack blob store, mirroring :class:`BackupStorageUnavailableError`: the
    object store surfaced a transport failure or a backend 5xx on the size probe or
    on the read the download routes stream from. Translating it at the seam keeps
    the raw storage type from crossing back into the servers layer, and lets the
    edge answer 503 ``storage_unavailable`` — a transient condition worth retrying
    unchanged, and distinct from :class:`ResourcePackNotFoundError`, which says the
    pack is gone and asking again is pointless.

    The store's writes raise it too. An upload that hits it inserted
    no row -- at most it left a blob no row names, for the resource-pack GC to
    reclaim -- and a retry uploads under a fresh id, so the upload
    route answers the same 503. A blob delete that hits it is logged by the delete
    use case instead of answered: the row is already gone by then, so there is
    nothing left for a retry to do, and the GC reclaims the blob.
    """


class ResourcePackStorageUnreachableError(ResourcePackStorageUnavailableError):
    """A resource pack delete got no answer from the store at all.

    The seam's translation of the storage ``ObjectStoreUnreachableError``, raised by
    ``ResourcePackStore.delete``. The resource-pack GC ends its pass on it, since
    every later delete would wait out the same timeouts; on the wider type it skips
    the one pack and goes on. A subclass, so every handler of the wider type still
    catches it.
    """


class ResourcePackInUseError(ServerError):
    """A resource pack cannot be deleted because it is assigned to servers.

    Raised by delete when one or more servers still reference the pack. The
    caller must remove the assignments first. The edge maps this to 409.
    """


class InvalidScheduleError(ServerError):
    """A schedule violated a domain invariant (the general scheduler).

    Base class for the schedule validation failures below; also raised directly
    for entity-state invariants (a disabled schedule carrying a ``next_run_at``).
    The edge maps the family to 422.
    """


class InvalidScheduleNameError(InvalidScheduleError):
    """A schedule name failed its validation rules (e.g. blank)."""


class InvalidScheduleCadenceError(InvalidScheduleError):
    """A cadence was not exactly one of cron / interval, or the value was invalid.

    A schedule fires on a cron expression XOR a fixed positive interval
    (DATABASE.md's ``ck_schedule_cadence_xor``); both, neither, a blank cron
    string, or a non-positive interval are rejected here.
    """


class InvalidCronExpressionError(InvalidScheduleError):
    """A cron expression failed the ``NextRunCalculator`` validation.

    It does not parse, or it has no occurrence in the schedule's timezone.
    Raised by the calculator adapter (cron parsing lives outside the domain); distinct
    from :class:`InvalidScheduleCadenceError`, which covers the cron-XOR-interval shape,
    not the expression itself.
    """


class InvalidScheduleTimezoneError(InvalidScheduleError):
    """A schedule timezone is not a known IANA zone (zoneinfo-validated)."""


class InvalidSchedulePayloadError(InvalidScheduleError):
    """A schedule's payload does not fit its action.

    ``command`` requires a non-blank single-line command and no warning steps;
    ``stop`` / ``restart`` accept up to five ``{offset_minutes, message}``
    warning steps (offsets positive, distinct, at most 120 minutes) and no
    command; ``start`` / ``backup`` accept neither.
    """


class ScheduleNotFoundError(ServerError):
    """A schedule operation targeted a schedule that does not exist for the server.

    Raised by read/update/delete/runs when the schedule id is unknown or belongs
    to a *different* server (or a server outside the path community): reported as
    not-found so no cross-server/community existence signal leaks (FR-COMM-3), the
    same posture as a missing server. The edge maps this to 404.
    """


class ScheduleNameAlreadyExistsError(ServerError):
    """Create/rename hit the per-server schedule name uniqueness constraint.

    A schedule name is unique within a server (DATABASE.md's
    ``uq_schedule_server_id_name``). The edge maps this to 409.
    """
