"""The local-filesystem ``Storage`` adapter (``FsStorage``), STORAGE.md Section 7.1.

Realizes the full :class:`~...domain.port.Storage` Port over a directory tree
rooted at ``<root>`` (Section 2), with the Section 4 atomic-publish mechanics:
stage into ``incoming/`` -> move into a fresh ``snapshots/<id>/`` -> atomic
``current`` symlink flip (same-directory ``os.replace`` of one symlink onto
another) -> parent-dir fsync -> reclaim the superseded snapshot. Single-file
writes (Section 4.4) stage under ``incoming/`` + fsync + atomic rename onto the
target, capturing the prior version first (Section 5). Path-traversal containment
(Section 6) is enforced here, as every backend must enforce it.

The same code serves the ``remote-fs`` family (Section 7.2) when ``<root>`` is a
POSIX mount honouring symlinks + atomic same-dir rename + atomic rename between
directories + close-to-open consistency; no separate code path is required.

Wire format: the hydrate/snapshot byte stream is a **tar stream** of the working
set (stdlib :mod:`tarfile`); the data-plane transport carries it verbatim.
Backups are self-contained ``tar.gz`` archives; the archive codec is
adapter-internal (STORAGE.md Section 2).

Blocking filesystem/tar work runs in a worker thread via
:func:`asyncio.to_thread` so the async Port methods do not stall the event loop.
The hydrate stream is generated incrementally on a producer thread; a failure
there is re-raised to the async consumer so a truncated transfer ends with an
error rather than a silent EOF.
"""

from __future__ import annotations

import abc
import asyncio
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import datetime as dt
import enum
import errno
import functools
import gzip
import hashlib
import inspect
import io
import json
import logging
import os
import posixpath
import re
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Buffer,
    Callable,
    Coroutine,
    Iterator,
)
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol, TypeVar

from mc_server_dashboard_api import upstream_json
from mc_server_dashboard_api.archive_member import (
    STORAGE_HEADER_LIMITS,
    CappedReader,
    EndCheckedReader,
    GzipReader,
    HeaderCheckedTarInfo,
    is_canonical_name,
    traversal_reason,
    without_tar_root_prefix,
)
from mc_server_dashboard_api.member_name import key_bytes
from mc_server_dashboard_api.storage.adapters.failure_seam import (
    FailureSeam,
    PublishPhase,
)
from mc_server_dashboard_api.storage.domain.errors import (
    ArchiveTooLargeError,
    ArchiveUnreadableError,
    FileTooLargeToReadError,
    IncompleteTransferError,
    IntegrityCheckError,
    MissingRegionsError,
    NameTooLongError,
    NotFoundError,
    PathIsADirectoryError,
    PathOccupiedError,
    PathTraversalError,
    PrunedStoreError,
    PublisherFencedError,
    RestorePartiallyPublishedError,
    RestorePublicationUnknownError,
    SnapshotHandleError,
    StaleGenerationError,
    StorageUnavailableError,
    StorageUnreachableError,
    SymlinkRefusedError,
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
    KeptBackup,
    PropertiesCheck,
    PublisherFence,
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
    archive_read_errors_as_verdicts,
    member_name_reason,
    refuse_unrestorable_member,
)
from mc_server_dashboard_api.storage.integrity.region import (
    WorkingSetReport,
    check_missing_regions,
    check_working_set,
)

if TYPE_CHECKING:
    from _typeshed import SupportsRead

    from mc_server_dashboard_api.storage.adapters.ownership import FsStoreOwnership

_LOG = logging.getLogger(__name__)

# Read/stream chunk size for hydrate / JAR egress.
_CHUNK = 1024 * 1024
_DEFAULT_VERSION_RETENTION = 10
# Age threshold below which a spool temp file is left alone by the sweep.
# ``sweep()`` runs at startup and on an interval, so it can
# meet a ``.backup.*.tmp`` spool or a ``versions/`` capture temp that a live write
# is still filling. No lease or lock pins those, so this mtime guard is what keeps
# them safe, as the lease guard does for ``incoming/``. It holds
# because every write refreshes the mtime and each writer fills its spool from a
# local source without pausing (the leased ``current/``, an upload body already in
# memory, a local file), so a live spool is never this stale.
_SPOOL_SWEEP_MIN_AGE_S = 3600

# Decompressed-size cap for restore extraction. The compressed archive body is
# bounded on the way in, but a gzip member can expand ~1000x; the cumulative
# DECOMPRESSED bytes are counted as members are extracted so a bomb cannot fill the
# disk. 8 GiB bounds the amplification while covering a real Minecraft
# world. Every byte of the
# decompressed stream counts, as at the upload gate, whose cap is the same 8 GiB,
# and the backup writer stays under it.
_DEFAULT_MAX_RESTORE_BYTES = 8 * 1024 * 1024 * 1024

# The most members a backup the writer writes may hold, files and directories:
# the backup upload gate's entry cap, so a backup the platform writes uploads
# again. Restore has no entry cap.
_DEFAULT_MAX_BACKUP_ENTRIES = 1_000_000

# The backoff of ``_under_server_lock``'s wait for the server lock.
_LOCK_POLL_INITIAL_SECONDS = 0.005
_LOCK_POLL_MAX_SECONDS = 0.1

# How long a thread that holds the server lock waits for a fence it runs on the
# event loop. A fence answers in milliseconds, and the lifecycle
# lock's check bounds itself at about 7 s, so this bound only stops a fence the
# loop never runs, or one with no bound of its own. A minute is far past both, and
# short next to the minutes a large world's prune holds the lock to pack it. The
# wait checks this often that the loop still runs: a stopped loop never answers.
_FENCE_TIMEOUT_SECONDS = 60.0
_FENCE_POLL_SECONDS = 0.1

# The errnos every fs Port operation translates to a retryable "store unavailable"
# outcome. The object backend answers a backend 5xx / transport failure with
# ``ObjectStoreUnavailableError`` on every Port operation; translating these at the
# fs Port boundary (the ``_translating_io_faults_on`` class decorator below, and
# the stream generators for the bytes a stream yields) gives the same physical
# fault the same answer: the servers seams map :class:`StorageUnavailableError` to
# ``503 storage_unavailable`` for both.
#
# TRANSLATED — transient device/mount faults a retry can plausibly clear:
#   EIO    a low-level I/O error reading/writing the medium
#   ENODEV the backing device is gone (an unmounted/pulled volume)
#   ENXIO  no such device or address (the device vanished under an open path)
#   ESTALE a stale handle — the remote-fs (Section 7.2) mount moved under us
#   EBUSY  the resource is busy (a transient mount/lock contention)
#
# TRANSLATED — the networked-mount transport family. Same remote-fs
# (Section 7.2) rationale as ESTALE, one step lower in the stack: there the handle
# went stale, here the transport to the file server broke. A disconnected or
# timed-out mount is transient and retryable, which is what a 503 says:
#   ETIMEDOUT    the operation timed out against the file server
#   ENOTCONN     the transport is not connected
#   EHOSTDOWN    the file server host is down
#   EHOSTUNREACH no route to the file server host
#   ENETDOWN     the local network is down
#   ENETUNREACH  the file server's network is unreachable
#
# TRANSLATED — this process is out of file descriptors:
#   EMFILE       ``delete_dir`` and the rename measure hold a descriptor a level
#                of the tree they walk, so a few deep walks at once can meet the
#                limit; the descriptors come free as the other work ends
#
# EXCLUDED as standing conditions — a 503 would invite a client to retry forever and
# hide the real cause from the operator, so these stay a 500 (the honest "the server
# is misconfigured / out of resources" signal), deliberately NOT translated:
#   EACCES, EPERM  a permission/ownership problem — a permanently misconfigured
#                  backup directory is not a transient outage
#   EROFS          the filesystem is read-only; on ext4 this is often the terminal
#                  state after the kernel remounts ro on errors — an operator must
#                  act, retrying never clears it, so it stays a 500
#   ENOSPC, EDQUOT the disk / quota is full — a resource-exhaustion condition an
#                  operator resolves, not a transient the client should hammer
#
# EXCLUDED as "not this file" — already the read side's miss set (``NotFoundError``,
# ``_NOT_A_READABLE_FILE``) and disjoint from the set above by
# construction: ENOENT, EISDIR, ENOTDIR, ELOOP, ENAMETOOLONG. ENOENT in particular
# stays the existing miss.
_STORE_UNAVAILABLE_ERRNOS = frozenset(
    {
        errno.EIO,
        errno.ENODEV,
        errno.ENXIO,
        errno.ESTALE,
        errno.EBUSY,
        errno.ETIMEDOUT,
        errno.ENOTCONN,
        errno.EHOSTDOWN,
        errno.EHOSTUNREACH,
        errno.ENETDOWN,
        errno.ENETUNREACH,
        errno.EMFILE,
    }
)

# The part of the set above that says the store itself is gone, not one file:
# the device vanished, the remote-fs mount went stale, or its
# transport broke, so every later delete would fail too, often after a timeout. EIO
# is one of them: a soft NFS mount reports a server that stopped
# answering as EIO, and an unlink reads no file data, so a bad block in one file is
# an unlikely cause. EBUSY is left out because it is about one file (a file in use),
# and a GC pass skips such a file and goes on rather than ending. EMFILE is left out
# because it is about this process, not the store. EROFS is not in the set above at
# all: a read-only filesystem is a whole-filesystem state, but each delete fails at
# once, so the pass skips the JAR and its consecutive-failure stop ends it
# (``gc_pass``).
_STORE_UNREACHABLE_ERRNOS = _STORE_UNAVAILABLE_ERRNOS - {errno.EBUSY, errno.EMFILE}

# A failing disk or mount fails every operation until it recovers, so each errno
# that :func:`_translating_io_faults` translates is logged at WARNING at most once
# in this many seconds.
_IO_FAULT_WARNING_INTERVAL_SECONDS = 30.0
_io_fault_warnings: dict[int, float] = {}

_R = TypeVar("_R")
_C = TypeVar("_C", bound=type)


@contextlib.contextmanager
def _translating_io_faults() -> Iterator[None]:
    """Translate a transient I/O ``OSError`` into :class:`StorageUnavailableError`.

    The fs counterpart of the object client's ``_translating_backend_faults``:
    a transient device/mount fault (``_STORE_UNAVAILABLE_ERRNOS``)
    surfaces as the same retryable storage type the object backend raises, which the
    servers seams then map to the identical ``503 storage_unavailable``.

    The fs adapter applies it at the Port (:func:`_translating_io_faults_on`). The
    object adapter's local I/O is its spools alone, so there the helpers that run a
    spool's jobs off the loop apply it, each to the fault of its own job: what the
    caller's stream raises as it is spooled is no job's fault and keeps its type.

    Every other ``OSError`` propagates unchanged: the excluded standing conditions
    (EACCES / EPERM / EROFS / ENOSPC / EDQUOT) stay a 500, and the read-side miss
    errnos are already turned into :class:`NotFoundError` before they reach here.
    ``gzip.BadGzipFile`` is an ``OSError`` subclass with ``errno=None`` (a corrupt
    archive, not an outage), so the errno filter leaves it — and every other
    ``errno``-less ``OSError`` — untouched.

    A translated fault is logged here (:func:`_log_io_fault`), so a nested use logs
    it once: the outer one meets the storage type, not the ``OSError``. The storage
    type's message leaves the fault out, so a caller that logs it does not name the
    fault again.
    """

    try:
        yield
    except OSError as exc:
        if exc.errno in _STORE_UNAVAILABLE_ERRNOS:
            _log_io_fault(exc.errno, exc)
            raise StorageUnavailableError("fs storage unavailable") from exc
        raise


def _log_io_fault(code: int, exc: OSError) -> None:
    """Log ``exc``, of errno ``code``, as it is about to be answered as unavailable.

    A route answers the storage type with a bare 503, so this line is where an
    operator reads the cause. The path is the one the ``OSError`` names: a fault on
    an open descriptor, such as a read, names none.
    """

    now = time.monotonic()
    last = _io_fault_warnings.get(code)
    if last is not None and now - last < _IO_FAULT_WARNING_INTERVAL_SECONDS:
        return
    _io_fault_warnings[code] = now
    _LOG.warning(
        "storage I/O fault, answered as storage unavailable (%s: %s): faults with "
        "this errno are not logged again for %g s",
        errno.errorcode[code],
        exc,
        _IO_FAULT_WARNING_INTERVAL_SECONDS,
    )


def _translating_io_faults_on(port: type[abc.ABC]) -> Callable[[_C], _C]:
    """Apply :func:`_translating_io_faults` to every method of the Port ``port``.

    The whole adapter has one errno posture: each abstract
    method of ``port`` is wrapped where the decorated class defines it, so no Port
    operation, one added later included, raises a transient fault as a raw
    ``OSError``. The wrapper is the outermost layer, so the adapter's own errno
    handling inside an operation (a miss turned into :class:`NotFoundError`, a gone
    JAR store into :class:`StorageUnreachableError`) still sees the raw ``OSError``
    first. A coroutine is translated for its whole run, a plain method for its call.
    The streams a plain method returns do their I/O later, as they are iterated, so
    the generators that make them (:func:`_file_stream`,
    :func:`_leased_file_stream`, :func:`_tar_stream`) translate it themselves.
    """

    def apply(cls: _C) -> _C:
        for name in port.__abstractmethods__:
            setattr(cls, name, _translating(vars(cls)[name]))
        return cls

    return apply


def _translating(method: Callable[..., Any]) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(method):

        @functools.wraps(method)
        async def translated_coroutine(*args: Any, **kwargs: Any) -> Any:
            with _translating_io_faults():
                return await method(*args, **kwargs)

        return translated_coroutine

    @functools.wraps(method)
    def translated(*args: Any, **kwargs: Any) -> Any:
        with _translating_io_faults():
            return method(*args, **kwargs)

    return translated


# A spool :func:`_make_spool` made in the system temp dir, by its process.
_TEMP_DIR_SPOOL = re.compile(
    r"\.(?:backup|final|fsck|jar|restore|snapshot)\.\w+\.(\d+)\.(?:tar\.gz|tar|tmp)"
)


def _make_spool(prefix: str, suffix: str, directory: Path | None) -> Path:
    """Create an empty temp file, closing its fd before returning.

    One in the system temp dir (no ``directory``) carries this process's id in its
    name, so a later start can tell that a killed process left it
    (:func:`reclaim_temp_dir_spools`).
    """

    if directory is None:
        suffix = f".{os.getpid()}{suffix}"
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    os.close(fd)
    return Path(name)


def reclaim_temp_dir_spools() -> None:
    """Remove the spools killed processes left in the system temp dir.

    Call it before this process makes a spool: one that carries this process's id is
    then an earlier process's, as in a container restarted in place, where the ids
    repeat. One of another running process stays, such as an integrity sweep's beside
    the API. One that cannot be removed is logged and left.
    """

    for path in Path(tempfile.gettempdir()).iterdir():
        spool = _TEMP_DIR_SPOOL.fullmatch(path.name)
        if spool is None or _is_another_running_process(int(spool[1])):
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            _LOG.warning("could not remove the leftover spool %s: %s", path, exc)
        else:
            _LOG.info("removed the spool %s, which a killed process left", path)


def _is_another_running_process(pid: int) -> bool:
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        pass
    return True


def _reclaim_orphan(
    reclaim: Callable[[_R], None], acquiring: asyncio.Future[_R]
) -> None:
    if not acquiring.cancelled() and acquiring.exception() is None:
        reclaim(acquiring.result())


async def _acquire_off_loop(
    reclaim: Callable[[_R], None], fn: Callable[..., _R], *args: Any
) -> _R:
    """Run ``fn(*args)`` — a job that acquires something — off the loop.

    A cancel during the await does not stop the worker thread: what it goes on to
    acquire would be owned by no one. So the job is awaited shielded, and a
    cancelled caller hands the still-running job a callback that passes what it
    acquired to ``reclaim`` once it finishes.
    ``reclaim`` runs on the loop, so it must not block. A fault of the job is
    translated (:func:`_translating_io_faults`).
    """

    acquiring = asyncio.get_running_loop().run_in_executor(None, fn, *args)
    try:
        with _translating_io_faults():
            return await asyncio.shield(acquiring)
    except asyncio.CancelledError:
        acquiring.add_done_callback(functools.partial(_reclaim_orphan, reclaim))
        raise


def _unlink_orphaned_spool(spool: Path) -> None:
    """Remove a spool whose creator was cancelled before it could own it."""

    spool.unlink(missing_ok=True)


def _unlink_orphaned_archive(archive: Path) -> None:
    """Remove a backup archive whose creator was cancelled before it returned."""

    archive.unlink(missing_ok=True)


def _release_orphaned_lease(leased: tuple[Path, Callable[[], None]]) -> None:
    """Release a reader lease whose taker was cancelled before it could own it."""

    _path, release = leased
    release()


def _close_orphaned_handle(handle: io.BufferedReader) -> None:
    """Close a file whose opener was cancelled before it could own it."""

    handle.close()


def _close_orphaned_read(opened: tuple[io.BufferedReader, Callable[[], None]]) -> None:
    """Close and release a leased file whose opener was cancelled before owning it."""

    handle, release = opened
    try:
        handle.close()
    finally:
        release()


def _open_releasing_on_fault(
    release: Callable[[], None], path: Path, not_found: str
) -> tuple[io.BufferedReader, Callable[[], None]]:
    """Open ``path`` for a stream whose lease ``release`` releases, or release it."""

    try:
        return _open_readable_sync(path, not_found), release
    except BaseException:
        release()
        raise


def _release_after_read(
    release: Callable[[], None], reading: asyncio.Future[Any]
) -> None:
    """Release a leased read's lease once its job finishes.

    A caller cancelled before the job finished no longer observes the job's fault,
    so the fault is marked retrieved here; a caller still awaiting receives it
    through the shield.
    """

    if not reading.cancelled():
        reading.exception()
    release()


async def _create_spool(
    prefix: str, suffix: str, directory: Path | None = None
) -> Path:
    """Create a temp spool off the loop, reclaiming it if the caller is cancelled.

    The thread closes the fd itself, and a cancelled caller's spool is removed
    once it exists. ``directory`` defaults to the system
    temp dir.
    """

    return await _acquire_off_loop(
        _unlink_orphaned_spool, _make_spool, prefix, suffix, directory
    )


# Spool removals still running after their caller stopped waiting:
# the strong reference keeps a cancelled caller's removal alive to the end.
_SPOOL_DISPOSALS: set[asyncio.Future[None]] = set()


def _spool_disposal_done(spool: Path, disposal: asyncio.Future[None]) -> None:
    _SPOOL_DISPOSALS.discard(disposal)
    fault = None if disposal.cancelled() else disposal.exception()
    if isinstance(fault, OSError):
        _LOG.warning("could not remove the spool %s: %s", spool, fault)
        return
    if disposal.cancelled() or fault is not None:
        # The unlink never ran: the loop cancelled the removal at shutdown, which
        # drops an unlink still queued for a worker, or the executor had already
        # shut down. Remove the spool here instead: one blocking unlink in this
        # rare case beats leaking an archive-sized file.
        try:
            os.unlink(spool)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _LOG.warning("could not remove the spool %s: %s", spool, exc)


def _start_spool_disposal(spool: Path) -> asyncio.Future[None]:
    """Start removing ``spool`` off the loop as its own task."""

    disposal = asyncio.ensure_future(asyncio.to_thread(spool.unlink, missing_ok=True))
    _SPOOL_DISPOSALS.add(disposal)
    disposal.add_done_callback(functools.partial(_spool_disposal_done, spool))
    return disposal


async def _discard_spool(spool: Path, *, raise_fault: bool) -> None:
    """Remove ``spool`` off the loop, surviving cancellation.

    The removal runs as its own shielded task, so cancelling the caller — once or
    repeatedly, even while the removal is still queued for an executor worker —
    stops only the wait, never the removal; a removal the loop cancels at
    shutdown falls back to a synchronous unlink. A failed removal is logged. With
    ``raise_fault`` it is also raised, a transient fault translated by the fs
    errno policy; without it the caller already has an outcome a cleanup fault
    must not replace: an error propagating, or a restore that published.
    """

    disposal = _start_spool_disposal(spool)
    if not raise_fault:
        with contextlib.suppress(OSError):
            await asyncio.shield(disposal)
        return
    with _translating_io_faults():
        await asyncio.shield(disposal)


async def _run_spool_writer(
    spool: Path,
    fn: Callable[..., _R],
    *args: Any,
    reclaim: Callable[[_R], None] | None = None,
) -> _R:
    """Run ``fn(*args)`` — a job that opens ``spool`` by path — off the loop.

    A cancel during the await does not stop the worker thread, and a job that
    opens the spool for writing recreates it if the cancelled caller has already
    removed it. So the job is awaited shielded, and a cancelled caller hands it a
    callback that removes the spool again once the job finishes.
    That caller no longer observes the job's fault, so the callback marks it
    retrieved; a caller still awaiting receives it. A job
    that returns what it opened passes ``reclaim``, which the callback hands that
    result to, as :func:`_acquire_off_loop` does. A fault of the job
    is translated (:func:`_translating_io_faults`).
    """

    def _dispose_after_write(finished: asyncio.Future[_R]) -> None:
        if not finished.cancelled():
            finished.exception()
        _start_spool_disposal(spool)
        if reclaim is not None:
            _reclaim_orphan(reclaim, finished)

    writer = asyncio.get_running_loop().run_in_executor(None, fn, *args)
    try:
        with _translating_io_faults():
            return await asyncio.shield(writer)
    except asyncio.CancelledError:
        writer.add_done_callback(_dispose_after_write)
        raise


def _flush_and_fsync(out: io.BufferedWriter) -> None:
    out.flush()
    os.fsync(out.fileno())


class _Closable(Protocol):
    def close(self) -> None: ...


def _log_close_fault(handle: _Closable, fault: BaseException) -> None:
    name = getattr(handle, "name", handle)
    _LOG.warning("could not close the abandoned file %s: %s", name, fault)


def _close_logging_fault(handle: _Closable) -> None:
    try:
        handle.close()
    except Exception as fault:
        _log_close_fault(handle, fault)


def _close_abandoned(handle: _Closable) -> None:
    """Close ``handle`` off the loop, from a loop callback.

    For a handle whose user was cancelled, so no one awaits the close: its fault is
    logged by the closing thread itself, needing no further loop turn. Off the
    loop, since closing a writing file or tar flushes it. The loop's teardown shuts
    its default executor down while cancelled jobs may still be finishing, and a
    shut-down executor refuses the close: it then runs on a thread of its own. If
    that thread cannot start either, the close runs here, on the loop: the last
    resort, as :func:`_close_off_loop`'s. Either way the close and
    its log run in the caller's context.
    """

    close = functools.partial(
        contextvars.copy_context().run, _close_logging_fault, handle
    )
    try:
        asyncio.get_running_loop().run_in_executor(None, close)
    except RuntimeError:  # "Executor shutdown has been called"
        try:
            threading.Thread(target=close).start()
        except RuntimeError:  # "can't start new thread"
            _close_logging_fault(handle)  # already in the caller's context


def _no_wake() -> None:
    pass


class _AwaitedClose:
    """A close run off the loop, its fault reported exactly once.

    While its caller awaits it, the caller raises the fault. Once that caller is
    cancelled, or its loop has closed, whichever side finds the other gone logs the
    fault, directly: a settlement handed to a stopped loop may never run. Each side
    reports only the fault it takes under the lock, so only one of them reports it.
    """

    def __init__(self, handle: _Closable) -> None:
        self._handle = handle
        self._lock = threading.Lock()
        self._fault: Exception | None = None
        self._abandoned = False

    def run(self, wake: Callable[[], object]) -> None:
        """Close the handle on this thread, then wake the caller, or log its fault."""

        fault = None
        try:
            self._handle.close()
        except Exception as exc:
            fault = exc
        with self._lock:
            self._fault = fault
            report = self._abandoned
        if not report:
            try:
                wake()
            except RuntimeError:  # the loop closed: no one is left to raise the fault
                report = True
        if report:
            self._log_fault()

    def abandon(self) -> None:
        """The caller was cancelled: log a fault already in, or leave it to the run."""

        with self._lock:
            self._abandoned = True
        self._log_fault()

    def raise_fault(self) -> None:
        fault = self._take_fault()
        if fault is not None:
            raise fault

    def _log_fault(self) -> None:
        fault = self._take_fault()
        if fault is not None:
            _log_close_fault(self._handle, fault)

    def _take_fault(self) -> Exception | None:
        """Claim the fault for reporting: the first to take it reports it."""

        with self._lock:
            fault, self._fault = self._fault, None
        return fault


async def _close_off_loop(handle: _Closable) -> None:
    """Close ``handle`` off the loop and wait for it, raising its fault.

    Shielded: a cancel while the close still waits for a worker would otherwise
    drop it, leaving the handle to the GC, so a cancelled caller's close goes on,
    its fault logged. A close the shut-down executor refuses runs on a thread of
    its own, as :func:`_close_abandoned`'s does, and is awaited the same way. If
    that thread cannot start either, the close runs here, on the loop: the last
    resort, so the handle is still closed, and what its close does still runs.
    The close and any log of its fault run in the caller's context.
    """

    loop = asyncio.get_running_loop()
    close = _AwaitedClose(handle)
    context = contextvars.copy_context()
    try:
        woken = loop.run_in_executor(None, context.run, close.run, _no_wake)
    except RuntimeError:  # "Executor shutdown has been called"
        woken = loop.create_future()
        wake = functools.partial(loop.call_soon_threadsafe, woken.set_result, None)
        try:
            threading.Thread(target=context.run, args=(close.run, wake)).start()
        except RuntimeError:  # "can't start new thread"
            close.run(_no_wake)
            close.raise_fault()
            return
    try:
        await asyncio.shield(woken)
    except asyncio.CancelledError:
        close.abandon()
        raise
    close.raise_fault()


class _OffLoopFile:
    """A file written by executor jobs and closed after the last.

    A cancel during a job's await does not stop the job's thread, which holds the
    buffered writer's lock while it writes. Closing the file on the loop then, as a
    ``with`` exit does, waits for that lock and flushes, blocking the whole loop.
    So each job is awaited shielded, and the close runs on an executor worker: see
    :func:`_writing_off_loop`. The closing thread runs ``release`` once the close
    has finished, whichever close it is. A fault of a job or of the awaited close is
    translated (:func:`_translating_io_faults`).
    """

    def __init__(self, out: io.BufferedWriter, release: Callable[[], None]) -> None:
        self._out = out
        self._closing = _ClosedThenReleased(out, release)
        self._last: asyncio.Future[Any] | None = None

    async def write(self, data: bytes) -> None:
        await self._run(self._out.write, data)

    async def sync(self) -> None:
        """Flush the file and fsync it."""

        await self._run(_flush_and_fsync, self._out)

    async def _run(self, fn: Callable[..., object], *args: Any) -> None:
        self._last = asyncio.get_running_loop().run_in_executor(None, fn, *args)
        with _translating_io_faults():
            await asyncio.shield(self._last)

    async def close(self) -> None:
        with _translating_io_faults():
            await _close_off_loop(self._closing)

    def abandon(self) -> None:
        """Close the file once its last job finishes, without waiting for it.

        That job's caller was cancelled and no longer observes its fault, so the
        fault is marked retrieved first.
        """

        if self._last is None:
            _close_abandoned(self._closing)
            return
        self._last.add_done_callback(
            functools.partial(
                _release_after_read, functools.partial(_close_abandoned, self._closing)
            )
        )


def _resolve(done: asyncio.Future[None]) -> None:
    if not done.done():
        done.set_result(None)


def _resolve_threadsafe(done: asyncio.Future[None]) -> None:
    """Resolve ``done`` from any thread; never raises.

    A loop already closed has no one left to tell.
    """

    with contextlib.suppress(RuntimeError):
        done.get_loop().call_soon_threadsafe(_resolve, done)


def _open_spool_releasing_on_fault(
    release: Callable[[], None], path: Path
) -> io.BufferedWriter:
    """Open the spool ``path`` for writing, or run ``release`` if that fails."""

    try:
        return open(path, "wb")
    except BaseException:
        release()
        raise


def _reclaim_late_spool(
    path: Path, release: Callable[[], None], handle: io.BufferedWriter
) -> None:
    """Close a spool opened after its writer was cancelled, then remove it again.

    The cancelled writer's caller removes the spool as it unwinds, possibly before
    the open recreates it, so the spool is removed once more, even if
    the close cannot be dispatched.
    """

    try:
        _close_abandoned(_ClosedThenReleased(handle, release))
    finally:
        _start_spool_disposal(path)


@contextlib.asynccontextmanager
async def _writing_off_loop(
    path: Path, *, track: Callable[[asyncio.Future[None]], None] | None = None
) -> AsyncIterator[_OffLoopFile]:
    """Open the spool ``path`` for writing, its open, writes and close off the loop.

    The open can block on slow filesystem metadata I/O, so it runs on a worker.
    A caller cancelled during it gets ``CancelledError`` at once;
    the file the open goes on to return is closed, and the spool it may have
    recreated after the caller removed it is removed again. A cancelled caller
    abandons the file (:meth:`_OffLoopFile.abandon`), so ``CancelledError``
    propagates at once. Any other exit awaits the close:
    the file is closed before the caller goes on, and a fault closing it is raised.

    ``track`` is handed a future that is done once no thread uses the file any
    more: from before the open to the end of whichever close runs, or to the end
    of an open that fails.
    """

    in_use: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    if track is not None:
        track(in_use)
    release = functools.partial(_resolve_threadsafe, in_use)
    try:
        handle = await _acquire_off_loop(
            functools.partial(_reclaim_late_spool, path, release),
            _open_spool_releasing_on_fault,
            release,
            path,
        )
    except asyncio.CancelledError:
        raise
    except BaseException:
        _resolve(in_use)  # the open may never have been submitted
        raise
    out = _OffLoopFile(handle, release)
    try:
        yield out
    except asyncio.CancelledError:
        out.abandon()
        raise
    except BaseException:
        await out.close()
        raise
    await out.close()


class _FsSnapshotHandle(SnapshotHandle):
    """Names one ``incoming/<transfer-id>/`` staging area for an in-flight snapshot."""

    def __init__(
        self, community_id: CommunityId, server_id: ServerId, transfer_id: str
    ):
        self.community_id = community_id
        self.server_id = server_id
        self.transfer_id = transfer_id
        # Set true on commit/abort so a reused handle is rejected (protocol safety).
        self.consumed = False


@_translating_io_faults_on(Storage)
class FsStorage(Storage):
    """Filesystem-backed :class:`Storage`.

    ``version_retention`` bounds per-file retained versions (Section 5; the config
    key is ``storage.version_retention``, CONFIGURATION.md Section 5.2).
    ``failure_seam`` is the crash-injection
    hook for tests (Section 4.3); production uses the no-op default.
    ``tar_member_hook`` is a test-only seam invoked just before each working-set
    member is added to the hydrate tar, so a test can inject a deterministic
    producer-thread failure and prove it surfaces to the consumer; production
    leaves it ``None``. ``ownership`` is the root's owner marker: with one, the
    sweep runs only while the marker names this installation (Section 4.3). The
    app always passes it.
    """

    def __init__(
        self,
        root: Path,
        *,
        version_retention: int = _DEFAULT_VERSION_RETENTION,
        max_restore_bytes: int = _DEFAULT_MAX_RESTORE_BYTES,
        max_backup_entries: int = _DEFAULT_MAX_BACKUP_ENTRIES,
        failure_seam: FailureSeam | None = None,
        tar_member_hook: Callable[[Path], None] | None = None,
        ownership: FsStoreOwnership | None = None,
    ) -> None:
        self._root = root
        self._ownership = ownership
        self._version_retention = version_retention
        self._max_restore_bytes = max_restore_bytes
        self._max_backup_entries = max_backup_entries
        self._seam = failure_seam or FailureSeam()
        self._tar_member_hook = tar_member_hook
        # The version each file's last edit kept, until that edit succeeds
        # (Section 5), keyed by the file's ring. Read and written under the
        # server lock. In memory, like that lock: a restart forgets every entry.
        self._pending_versions: dict[Path, str] = {}
        # Active-reader leases: a snapshot directory an open hydrate stream is
        # reading is held here (refcounted) so a concurrent publish/sweep does not
        # reclaim it out from under the reader. Guarded by ``_lease_lock`` because
        # leases are taken/released across worker threads (Section 4.3). Keyed by
        # the resolved snapshot path.
        self._leases: dict[Path, int] = {}
        # Active-staging handles: the ``incoming/<transfer>/`` dir of each in-flight
        # transfer is held here for the life of its handle (begin -> commit/abort)
        # so a concurrently scheduled sweep does not reclaim its staging dir out
        # from under the active stream. The ``incoming/write-<id>``
        # file of a single-file write is held here from before it exists until its
        # rename or removal. fs staging also has an on-disk
        # dir, but the dir alone cannot tell an in-flight transfer from a crash
        # leftover; this in-process set is the pin. A crash leftover has no
        # in-process handle by definition, so a fresh process's sweep still reclaims
        # it. Guarded by ``_lease_lock`` alongside the reader leases.
        self._active_staging: set[Path] = set()
        # Threaded jobs still using each staging dir, and the staging dirs whose
        # removal waits for them. Guarded by ``_lease_lock``.
        self._staging_jobs: dict[Path, set[asyncio.Future[Any]]] = {}
        self._staging_removals_due: set[Path] = set()
        # The removals of each staging dir under way, each owning the
        # removal owed when it ends. Guarded by ``_lease_lock``.
        self._staging_removers: dict[Path, int] = {}
        # In-flight publishes: the ``snapshots/<id>/`` dir a publish
        # moves its staging into is held here from before the move until its flip,
        # so the sweep keeps it. In process only, like the staging pins: the API is
        # one process per store (STORAGE.md Section 4.3). Guarded by ``_lease_lock``.
        self._publishing: set[Path] = set()
        self._lease_lock = threading.Lock()
        # Per-server publish/edit serialization. Every authoritative
        # mutation of ``current/`` and its generation marker — a snapshot commit, a
        # backup restore, and each in-place file edit — takes the server's lock for
        # the mutate+bump critical section. This closes the upload-window clobber the
        # pre-stream data-plane guard cannot: ``commit_snapshot`` re-reads the
        # generation and bumps under the same lock an edit takes, so an edit cannot
        # land between the commit's stale re-check and its pointer flip. Locks are
        # created lazily and never reclaimed (one per server is negligible; reclaim
        # would re-introduce the very race the lock closes). The bump operations run
        # on worker threads (``asyncio.to_thread``), so this is a ``threading.Lock``.
        # IN-PROCESS ONLY: this serializes within ONE process, like the in-process
        # staging leases; the API is one process per store (STORAGE.md Section 4.3).
        # Waiters take it through ``_under_server_lock``, which never parks a thread
        # on it.
        self._server_locks: dict[Path, threading.Lock] = {}
        self._server_locks_guard = threading.Lock()

    def _server_lock(
        self, community_id: CommunityId, server_id: ServerId
    ) -> threading.Lock:
        root = self._server_root(community_id, server_id)
        with self._server_locks_guard:
            lock = self._server_locks.get(root)
            if lock is None:
                lock = threading.Lock()
                self._server_locks[root] = lock
            return lock

    async def _under_server_lock(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        work: Callable[[], _R],
        *,
        reclaim: Callable[[_R], None] | None = None,
        staging: Path | None = None,
    ) -> _R:
        """Run ``work`` on a worker thread under the server lock; return its result.

        No thread ever blocks on the server lock here. A publish that holds it
        awaits its fence on the event loop, and that fence can need the default
        executor (a DNS lookup on a DB reconnect). A worker parked on the lock would
        take that capacity away from the fence. So each
        attempt only tries the lock, and runs ``work`` and releases on a worker
        thread if it got it; the wait between attempts is a sleep on the loop.

        ``reclaim`` is for a ``work`` that acquires something: a caller cancelled
        while ``work`` runs never receives its result, so ``reclaim`` is handed it
        once ``work`` finishes.

        ``staging`` is for a ``work`` that uses that staging dir: each attempt runs
        as a job on it (:meth:`_run_on_staging`).
        """

        def _reclaim_unless_held(outcome: _R | _LockHeld) -> None:
            if reclaim is not None and not isinstance(outcome, _LockHeld):
                reclaim(outcome)

        delay = _LOCK_POLL_INITIAL_SECONDS
        outcome: _R | _LockHeld
        while True:
            if staging is not None:
                outcome = await self._run_on_staging(
                    staging, self._run_if_unlocked, community_id, server_id, work
                )
            elif reclaim is None:
                outcome = await asyncio.to_thread(
                    self._run_if_unlocked, community_id, server_id, work
                )
            else:
                outcome = await _acquire_off_loop(
                    _reclaim_unless_held,
                    self._run_if_unlocked,
                    community_id,
                    server_id,
                    work,
                )
            if not isinstance(outcome, _LockHeld):
                return outcome
            await asyncio.sleep(delay)
            delay = min(delay * 2, _LOCK_POLL_MAX_SECONDS)

    def _run_if_unlocked(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        work: Callable[[], _R],
    ) -> _R | _LockHeld:
        """``work()`` under the server lock, or ``LOCK_HELD`` if the lock is held.

        The lock is taken and released within this call, so a cancelled caller
        cannot leave it held.
        """

        lock = self._server_lock(community_id, server_id)
        if not lock.acquire(blocking=False):
            return _LockHeld.LOCK_HELD
        try:
            return work()
        finally:
            lock.release()

    def _server_root(self, community_id: CommunityId, server_id: ServerId) -> Path:
        return (
            self._root
            / "communities"
            / str(community_id.value)
            / "servers"
            / str(server_id.value)
        )

    def _current_link(self, community_id: CommunityId, server_id: ServerId) -> Path:
        return self._server_root(community_id, server_id) / "current"

    def _current_dir(self, community_id: CommunityId, server_id: ServerId) -> Path:
        """Resolve the live snapshot directory, or raise NotFoundError if unpublished.

        Reads the ``current`` symlink and joins its target onto ``snapshots/``. The
        target is a bare snapshot name, never a path, so it cannot escape.
        """

        link = self._current_link(community_id, server_id)
        if not link.is_symlink():
            raise NotFoundError(f"no published snapshot for server {server_id.value}")
        target = os.readlink(link)
        snapshot = self._server_root(community_id, server_id) / target
        if not snapshot.is_dir():
            raise NotFoundError(
                f"current snapshot missing for server {server_id.value}"
            )
        return snapshot

    def _jars_dir(self) -> Path:
        return self._root / "jars"

    def _jar_path(self, key: JarKey) -> Path:
        return self._jars_dir() / f"{key.sha256}.jar"

    def _acquire_lease(self, snapshot: Path) -> None:
        with self._lease_lock:
            self._leases[snapshot] = self._leases.get(snapshot, 0) + 1

    def _release_lease(self, snapshot: Path) -> None:
        with self._lease_lock:
            remaining = self._leases.get(snapshot, 0) - 1
            if remaining > 0:
                self._leases[snapshot] = remaining
            else:
                self._leases.pop(snapshot, None)

    def _is_leased(self, snapshot: Path) -> bool:
        with self._lease_lock:
            return self._leases.get(snapshot, 0) > 0

    def _lease_current(
        self, community_id: CommunityId, server_id: ServerId
    ) -> tuple[Path, Callable[[], None]]:
        """Resolve current and lease it, verified against the reclaim race.

        After leasing, re-read ``current``. If it still matches, the lease was
        acquired before any reclaim decision. If it changed (concurrent flip),
        release and retry.
        """

        while True:
            current = self._current_dir(community_id, server_id)
            self._acquire_lease(current)
            try:
                recheck = self._current_dir(community_id, server_id)
            except BaseException:
                self._release_lease(current)
                raise
            if recheck == current:
                return current, self._lease_release(current)
            self._release_lease(current)

    def _lease_release(self, snapshot: Path) -> Callable[[], None]:
        """Release one lease on ``snapshot``; calls after the first are no-ops."""

        # A lock taken without blocking succeeds exactly once, from any thread.
        unreleased = threading.Lock()

        def release() -> None:
            if unreleased.acquire(blocking=False):
                self._release_lease(snapshot)

        return release

    async def _read_leased(
        self,
        snapshot: Path,
        fn: Callable[..., _R],
        *args: Any,
        reclaim: Callable[[_R], None] | None = None,
    ) -> _R:
        """Run ``fn(*args)`` — a job that reads ``snapshot`` — off the loop.

        The caller holds a lease on ``snapshot``. A cancel during the await does not
        stop the worker thread, and the cancelled caller releases its lease as it
        unwinds, while the thread is still reading. So the job takes
        a lease of its own, which the job's done-callback releases. The job is
        awaited shielded, so that callback runs only once the thread has finished.
        A cancelled caller hands what the job returns to ``reclaim``, as
        :func:`_acquire_off_loop` does.
        """

        self._acquire_lease(snapshot)
        release = self._lease_release(snapshot)
        try:
            reading = asyncio.get_running_loop().run_in_executor(None, fn, *args)
        except BaseException:
            release()
            raise
        reading.add_done_callback(functools.partial(_release_after_read, release))
        try:
            return await asyncio.shield(reading)
        except asyncio.CancelledError:
            if reclaim is not None:
                reading.add_done_callback(functools.partial(_reclaim_orphan, reclaim))
            raise

    def _register_staging(self, staging: Path) -> None:
        with self._lease_lock:
            self._active_staging.add(staging)

    def _release_staging(self, staging: Path) -> None:
        with self._lease_lock:
            self._active_staging.discard(staging)

    def _is_staging_active(self, staging: Path) -> bool:
        with self._lease_lock:
            return staging in self._active_staging

    def _register_publish(self, snapshot: Path) -> None:
        with self._lease_lock:
            self._publishing.add(snapshot)

    def _release_publish(self, snapshot: Path) -> None:
        with self._lease_lock:
            self._publishing.discard(snapshot)

    def _is_publishing(self, snapshot: Path) -> bool:
        with self._lease_lock:
            return snapshot in self._publishing

    async def _run_on_staging(
        self,
        staging: Path,
        fn: Callable[..., _R],
        *args: Any,
        reclaim: Callable[[_R], None] | None = None,
    ) -> _R:
        """Run ``fn(*args)`` — a job that uses ``staging`` — off the loop.

        A cancel during the await does not stop the worker thread, and the cancelled
        caller discards the staging as it unwinds, while the thread is still using
        it. So the job is counted against the staging until it is
        settled, and :meth:`_discard_staging` leaves the removal to the last job
        settled. A job that has finished by the time the await ends is settled
        before the caller resumes; the job's done-callback may still only be queued
        then, as for one that finished before ``run_in_executor`` returned. A job
        still running is settled by that callback: the job is awaited shielded, so
        the callback runs only once the thread has finished. A cancelled caller
        hands what the job returns to ``reclaim``, as :func:`_acquire_off_loop` does.
        """

        job = asyncio.get_running_loop().run_in_executor(None, fn, *args)
        self._count_on_staging(staging, job)
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            if reclaim is not None:
                job.add_done_callback(functools.partial(_reclaim_orphan, reclaim))
            raise
        finally:
            if job.done():
                self._settle_staging_job(staging, job)

    def _count_on_staging(self, staging: Path, job: asyncio.Future[Any]) -> None:
        """Count ``job`` against ``staging`` until it is settled."""

        with self._lease_lock:
            self._staging_jobs.setdefault(staging, set()).add(job)
        job.add_done_callback(functools.partial(self._settle_staging_job, staging))

    def _settle_staging_job(self, staging: Path, job: asyncio.Future[Any]) -> None:
        """Stop counting the finished ``job`` against ``staging``; idempotent."""

        with self._lease_lock:
            jobs = self._staging_jobs.get(staging)
            if jobs is None or job not in jobs:
                return
            jobs.discard(job)
            if not job.cancelled():
                # A cancelled caller no longer observes the job's fault.
                job.exception()
            if jobs:
                return
            del self._staging_jobs[staging]
            if (
                staging not in self._staging_removals_due
                or staging in self._staging_removers
            ):
                return
            self._staging_removals_due.discard(staging)
            self._staging_removers[staging] = 1
        self._schedule_staging_removal(staging)

    def _schedule_staging_removal(self, staging: Path) -> None:
        """Start a deferred removal of ``staging``, counted in ``_staging_removers``.

        The caller counts it, in the locked section that decides it is owed, so the
        lease has an owner throughout. Its job is submitted here and
        counted against the staging, and the job's end ends the removal: there is
        no task that a cancel could catch before its job exists. A shut-down
        executor refuses the job, as at the loop's teardown: the removal then runs
        here, once, on the loop, and a fault is logged.

        The fallback catches any ``RuntimeError`` from the submit, including "can't
        start new thread", so a live loop can stall for the length of the removal.
        That is deliberate: leaving the tree instead would leak its disk, a staging
        under ``incoming/`` until the next sweep pass
        (``storage_sweep.interval_seconds``, a day by default) or a restart, and
        the backup fsck's staging in local temp, which no sweep reaches, until it
        is removed.
        """

        try:
            job = asyncio.get_running_loop().run_in_executor(None, _rmtree, staging)
        except RuntimeError:  # "Executor shutdown has been called"
            try:
                _rmtree(staging)
            except Exception:
                _log_staging_removal_fault(staging)
            self._end_staging_removal(staging)
            return
        # The order is load-bearing: the job must be settled before the removal
        # ends, or the end finds its own job, marks the removal due again, and the
        # settle then schedules another removal, and so on without end.
        self._count_on_staging(staging, job)
        job.add_done_callback(functools.partial(self._end_deferred_removal, staging))

    def _end_deferred_removal(self, staging: Path, job: asyncio.Future[None]) -> None:
        fault = None if job.cancelled() else job.exception()
        if fault is not None:
            _log_staging_removal_fault(staging, fault)
        self._end_staging_removal(staging)

    async def _discard_staging(self, staging: Path, *, raise_fault: bool) -> None:
        """Remove ``staging`` and release its lease once no thread uses it.

        While a job counted against it (:meth:`_count_on_staging`) still runs, the
        removal is left to the end of the last one and this returns at once; a
        fault there is logged and the staging is left, which the sweep reclaims
        under ``incoming/`` but not in local temp. Otherwise the
        removal runs now.
        """

        with self._lease_lock:
            if staging in self._staging_jobs:
                self._staging_removals_due.add(staging)
                return
        await self._remove_staging(staging, raise_fault=raise_fault)

    async def _remove_staging(self, staging: Path, *, raise_fault: bool) -> None:
        """Remove ``staging``, then release its lease.

        A fault is raised with ``raise_fault``. Without it the caller already has
        an outcome a cleanup fault must never replace, such as a restore's
        publication: the fault is logged, and the sweep reclaims the
        staging, mirroring the object restore's cleanup.

        The removal is a job on the staging (:meth:`_run_on_staging`), so a discard
        arriving while it runs is left to its end, as :meth:`_discard_staging` does
        for any job. Exactly one party then releases the lease, after
        the final removal (:meth:`_end_staging_removal`).
        """

        with self._lease_lock:
            self._staging_removers[staging] = self._staging_removers.get(staging, 0) + 1
        try:
            await self._run_on_staging(staging, _rmtree, staging)
        except Exception:
            if raise_fault:
                raise
            _log_staging_removal_fault(staging)
        finally:
            self._end_staging_removal(staging)

    def _end_staging_removal(self, staging: Path) -> None:
        """End one removal of ``staging``: release its lease or hand it on.

        The lease is released once, by the removal that ends last with nothing left
        owed. While a removal is under way, the end of a job leaves a removal due to
        it rather than scheduling one, so whichever way the removal ends, the
        removal ending last decides:

        - another removal of the staging is still under way (a discard landed
          after one's job ended, before that one resumed): that one decides;
        - a job still uses the staging (the removal's own, its caller cancelled, or
          one begun meanwhile): a removal is due at the end of the last one, which
          then owns the lease;
        - a discard arrived while it ran: it hands the lease to a rerun of the
          removal, counted here, which runs even if this one failed;
        - otherwise it releases the lease.
        """

        with self._lease_lock:
            removers = self._staging_removers.pop(staging) - 1
            if removers:
                self._staging_removers[staging] = removers
                return
            if staging in self._staging_jobs:
                self._staging_removals_due.add(staging)
                return
            rerun = staging in self._staging_removals_due
            self._staging_removals_due.discard(staging)
            if rerun:
                self._staging_removers[staging] = 1
        if rerun:
            self._schedule_staging_removal(staging)
        else:
            self._release_staging(staging)

    def _contained(self, base: Path, rel_path: RelPath) -> tuple[str, str]:
        """Contain ``rel_path`` under ``base``; return (literal join, realpath).

        ``RelPath`` already rejected absolute paths and ``..`` at the string level;
        this catches the filesystem vector — a symlink component that resolves out
        of ``base``. Containment is decided on the fully resolved candidate and is
        decided FIRST, so a link out of the root keeps reporting the escape rather
        than being downgraded to the symlink refusal the callers below apply.

        The literal join is built under the ALREADY-REAL base, so comparing it
        against the realpath asks precisely "did resolving this path cross a
        symlink?" — the whole per-component rule, out of the realpath every resolve
        already paid for and a string compare. The comparison
        classifies every shape: a plain path matches; a symlink at any position does
        not; a loop, an over-long component and a missing path all match
        (:func:`_realpath` leaves them literal) and so fall through to the caller's
        open, which answers them. A fault while resolving a
        component is raised, never read as "no link".
        """

        base_real = _realpath(base)
        literal = os.path.join(base_real, *rel_path.parts)
        resolved = _realpath(base.joinpath(*rel_path.parts))
        if resolved != base_real and not resolved.startswith(base_real + os.sep):
            raise PathTraversalError(
                f"rel_path {rel_path.value!r} escapes the server root"
            )
        return literal, resolved

    def _safe_target(self, base: Path, rel_path: RelPath) -> Path:
        """The MUTATION / ``path_exists`` resolve: containment, then no link PARENT.

        A mutation that followed an intermediate link would edit, move or destroy
        something no read can reach and no listing describes, through a name the
        browser draws under a different parent — so the parent chain refuses here
        exactly as it does for a read. ``path_exists`` resolves the
        same way for the same reason.

        Returns the LITERAL join rather than the realpath, so a mutation sees the
        leaf DIRENT: a leaf link comes back as the link itself, which is what makes
        ``target.is_symlink()`` meaningful and lets each mutation act on the dirent
        the listing describes -- ``delete_file`` unlinks a leaf link, every other
        mutation refuses it. Once the parent chain is clean the
        literal join equals the realpath for every path whose leaf is not a link,
        so this changes only the leaf-link case. (``path_exists`` calls this purely
        for the containment / parent-symlink refusal and answers from its own
        ``lstat`` of the unresolved join, so its leaf semantics are unaffected.)
        """

        literal, resolved = self._contained(base, rel_path)
        if resolved != literal and _crosses_a_symlink_parent(literal):
            raise SymlinkRefusedError(
                f"rel_path {rel_path.value!r} resolves through a symlink"
            )
        return Path(literal)

    def _safe_read_target(self, base: Path, rel_path: RelPath) -> Path:
        """A READ's resolve: containment, then refuse a symlink at ANY component.

        A listing describes each entry as the dirent it is rather than as its
        target, so a read that still followed the link would contradict the very
        listing that offered it: the entry's listed size is the link's, and
        ``DownloadFile`` hands that size straight to a ``Content-Length`` header
        whose body then comes from this read -- a protocol abort, not a cosmetic
        mismatch -- while the content search's per-file memory cap gates on that
        same listed size and would let a link to a huge file through.
        A LISTING resolves through here too: reaching a directory by
        following a link the listing just described as a file is the same
        contradiction one level up, and the download endpoint picks its single-file
        or directory-zip branch by probing ``list_dir`` on the entry's own path, so
        a probe that followed the link zipped a subtree for an entry the file
        browser draws as a file.

        EVERY component is refused, not only the leaf, as the Worker refuses at
        every component, so a path answers the same at rest and while running.
        A working set cannot legitimately carry a
        symlink at all (uploads refuse symlink members, the Worker's snapshot tar
        skips them, hydrate rejects them), so one rule forecloses a shape that only
        arrives out of band.

        The resolution of the working-set root is never in question: ``current`` IS
        a symlink, but ``_current_dir`` readlinks it and passes the resolved
        snapshot DIRECTORY as ``base``, so no component seen here is the root's own
        link.

        Returns the LITERAL join for the caller to open. It equals the realpath by
        construction once the comparison has passed, so this only makes explicit
        that nothing was followed. Residue: a window remains between this
        comparison and the caller's open, and at rest only operator SSH can race
        it. Closing it wants an ``O_NOFOLLOW`` open.
        """

        literal, resolved = self._contained(base, rel_path)
        if resolved != literal:
            raise SymlinkRefusedError(
                f"rel_path {rel_path.value!r} resolves through a symlink"
            )
        return Path(literal)

    def sweep(self) -> None:
        """Reclaim orphaned staging and superseded snapshots, idempotently.

        Keyed off the live ``current`` target (Section 4.3): for every server, every
        ``snapshots/<id>/`` not pointed at by ``current`` is unreferenced and is
        removed, and every leftover ``incoming/`` entry is removed: a transfer's
        staging dir, or the staged file of a single-file write.
        Safe to re-run; never touches the snapshot ``current`` resolves to. Exposed
        for the API startup lifespan hook and the periodic sweep loop.

        Sweep-vs-flip race: a concurrent publish whose new snapshot
        directory was already in the iteration but whose pointer flip lands after
        the sweep started iterating would otherwise see the just-made-live snapshot
        as an orphan and delete it. The guard below re-reads the ``current`` symlink
        immediately before removing each candidate snapshot and skips it if the
        pointer now names it. This mirrors the object adapter's per-candidate
        pointer re-read.

        In-flight publish: between its move into ``snapshots/`` and
        its flip, a publish's new snapshot is named by no pointer. The publish
        registers it in memory before the move and releases it only after the
        flip, and a registered candidate is skipped. The registration is read
        before the pointer, so a candidate found unregistered was either flipped
        already, which the pointer read then shows, or abandoned. A hydrate
        reader's lease is read after the pointer: it is taken on the
        live snapshot and outlives the flip. The registration is in process, so
        this holds for the one API process a store has; a crashed process's
        abandoned snapshot is reclaimed by the next startup sweep, before the API
        serves.

        In-flight staging: a transfer staged but not yet committed is
        pinned by an in-process active-staging lease taken at ``begin_snapshot`` (and
        at ``restore_backup``) and released at commit/abort, so a sweep scheduled
        concurrently with an in-flight stage leaves its staging dir intact. A
        single-file write's staged file is pinned the same way until its rename.
        A crash leftover has no in-process handle by definition, so a
        fresh process's sweep still reclaims it.

        Ownership: a lease pins only this process's transfers, so on
        a root another database's API also uses, the sweep would delete that API's
        staging. The pass therefore re-reads the owner marker first and is refused,
        with an ERROR, unless the marker names this installation.
        """

        if self._ownership is not None:
            refusal = self._ownership.refusal_blocking()
            if refusal is not None:
                _LOG.error("storage sweep refused: %s", refusal)
                return
        communities = self._root / "communities"
        if not communities.is_dir():
            return
        for community in communities.iterdir():
            servers = community / "servers"
            if not servers.is_dir():
                continue
            for server in servers.iterdir():
                self._sweep_server(server)

    def _sweep_server(self, server_root: Path) -> None:
        snapshots = server_root / "snapshots"
        if snapshots.is_dir():
            for snap in sorted(snapshots.iterdir(), key=lambda p: p.name):
                # A snapshot a publish is still moving in is kept.
                # Checked before the pointer: a publish is released only after its
                # flip.
                if self._is_publishing(snap):
                    continue
                # Re-read the live name per candidate: a concurrent publish may
                # have flipped ``current`` onto this candidate after the iteration
                # started, as the object adapter's sweep re-reads its pointer.
                live = self._live_snapshot_name(server_root)
                if snap.name != live and not self._is_leased(snap):
                    _rmtree(snap)
        incoming = server_root / "incoming"
        if incoming.is_dir():
            for staging in incoming.iterdir():
                # Skip an in-flight transfer's staging dir or a write's staged
                # file: each is pinned by an active-staging lease until
                # commit/abort or the write's rename. A crash
                # leftover has no in-process handle, so it is not skipped.
                if not self._is_staging_active(staging):
                    _rmtree(staging)
        # Sweep stale ``.backup.*.tmp`` spools left by a crash mid-pack in
        # create_backup_from_current or mid-upload in put_backup. These
        # mirror the ``.final.*.tmp`` sweep prune_to_final_snapshot does at its own
        # write site; centralising backup tmp hygiene here covers both write paths.
        # An mtime age threshold skips a spool a live write may still be filling,
        # since the sweep also runs on an interval.
        backups = server_root / "backups"
        if backups.is_dir():
            for stale in backups.glob(".backup.*.tmp"):
                if _is_stale_spool(stale):
                    stale.unlink(missing_ok=True)
        # Sweep stale version-capture temp siblings (``.*.tmp``) left by a crash
        # mid-_atomic_copy. These sit inside ``versions/`` subtrees;
        # rglob covers arbitrarily nested rel_path directories.
        versions_root = server_root / "versions"
        if versions_root.is_dir():
            for stale in versions_root.rglob(".*.tmp"):
                if stale.is_file() and _is_stale_spool(stale):
                    stale.unlink(missing_ok=True)

    def _live_snapshot_name(self, server_root: Path) -> str | None:
        link = server_root / "current"
        if not link.is_symlink():
            return None
        # The symlink target is a relative ``snapshots/<id>`` path; the live name is
        # its final component.
        return Path(os.readlink(link)).name

    def open_hydrate_source(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        *,
        exclude: frozenset[str] = frozenset(),
    ) -> HydrateSource:
        # The live snapshot is resolved and leased on the FIRST iteration, not at
        # open time: a caller that opens the stream but never iterates/closes it
        # must not pin a snapshot forever (otherwise reclaim + sweep are starved).
        # Re-resolving on first read also means the leased snapshot is exactly the
        # one whose bytes are streamed (Section 4.3).
        #
        # The generation is read atomically with the lease under the per-server
        # lock: a bump between a standalone generation read and the deferred
        # lease would mislabel the served bytes, wedging the session's publishes.
        source = HydrateSource.__new__(HydrateSource)
        source.generation = None

        def _lease_with_generation() -> tuple[Path, Callable[[], None]]:
            server_root = self._server_root(community_id, server_id)
            path, release = self._lease_current(community_id, server_id)
            try:
                source.generation = self._read_generation(server_root)
            except BaseException:
                release()
                raise
            return path, release

        async def _open() -> tuple[Path, Callable[[], None]]:
            return await self._under_server_lock(
                community_id,
                server_id,
                _lease_with_generation,
                reclaim=_release_orphaned_lease,
            )

        source._inner = _tar_stream(_open, self._tar_member_hook, exclude)
        return source

    async def begin_snapshot(
        self, community_id: CommunityId, server_id: ServerId
    ) -> SnapshotHandle:
        transfer_id = uuid.uuid4().hex
        staging = self._staging_dir(community_id, server_id, transfer_id)
        # Pin the staging dir before it exists, since the sweep removes every
        # unpinned ``incoming/`` entry; commit/abort releases it.
        self._register_staging(staging)
        try:
            await asyncio.to_thread(staging.mkdir, parents=True, exist_ok=False)
        except BaseException:
            self._release_staging(staging)
            raise
        return _FsSnapshotHandle(community_id, server_id, transfer_id)

    def _staging_dir(
        self, community_id: CommunityId, server_id: ServerId, transfer_id: str
    ) -> Path:
        return self._server_root(community_id, server_id) / "incoming" / transfer_id

    async def write_snapshot(
        self,
        handle: SnapshotHandle,
        stream: ByteStream,
        *,
        expected_base: int | None = None,
    ) -> None:
        fs_handle = _as_fs_handle(handle)
        staging = self._staging_dir(
            fs_handle.community_id, fs_handle.server_id, fs_handle.transfer_id
        )
        # A concurrent delete's prune removes ``incoming/`` with the rest of the
        # working set, so staging gone before or while the spool is created can be
        # that delete.
        if not staging.is_dir():
            await self._refuse_if_pruned(fs_handle, staging, expected_base)
            raise SnapshotHandleError("snapshot staging area is gone")
        # Spool the incoming tar to a temp file in the staging dir (disk, bounded
        # RAM — never the whole working set in memory), then stream-extract it.
        # Extraction is sandboxed to ``staging`` (``_ingest_member_filter`` refuses
        # an absolute member and any member that resolves outside ``staging``), so
        # a hostile snapshot cannot escape. A
        # file-backed spool is used rather than an os.pipe->thread bridge: it keeps
        # RAM bounded just the same with far simpler code, and the bytes land on the
        # same disk the extraction targets anyway.
        async with self._refusing_pruned_staging(fs_handle, staging, expected_base):
            with _translating_io_faults():
                spool = await self._run_on_staging(
                    staging,
                    _make_spool,
                    ".snapshot.",
                    ".tar",
                    staging,
                    reclaim=_unlink_orphaned_spool,
                )
        try:
            # The write and the extraction reopen the spool by path, which a
            # concurrent delete's prune can have removed with the rest of
            # ``incoming/``.
            async with self._refusing_pruned_staging(fs_handle, staging, expected_base):
                # The spool's open, writes and close are staging work.
                async with _writing_off_loop(
                    spool, track=functools.partial(self._count_on_staging, staging)
                ) as out:
                    async for chunk in stream:
                        await out.write(chunk)
                await self._run_on_staging(staging, _extract_tar_into, spool, staging)
        except BaseException:
            await _discard_spool(spool, raise_fault=False)
            raise
        # A spool left in the staging would be published with it.
        await _discard_spool(spool, raise_fault=True)

    async def commit_snapshot(
        self,
        handle: SnapshotHandle,
        *,
        publisher: str | None = None,
        expected_base: int | None = None,
        publisher_fence: PublisherFence | None = None,
        declared_base: int | None = None,
    ) -> int:
        fs_handle = _as_fs_handle(handle)
        if fs_handle.consumed:
            raise SnapshotHandleError("snapshot handle already committed or aborted")
        staging = self._staging_dir(
            fs_handle.community_id, fs_handle.server_id, fs_handle.transfer_id
        )
        if not staging.is_dir():
            # A concurrent delete's prune removes ``incoming/`` with the rest of the
            # working set, so a staging area gone at commit can be that delete rather
            # than an incomplete transfer. Name it as the commit
            # re-check does.
            await self._refuse_if_pruned(fs_handle, staging, expected_base)
            raise IncompleteTransferError("no completed staging area to publish")
        # The steps below run outside the server lock, so the same prune can remove
        # the staging while they read it; each one names that delete.
        # The "proven complete" gate (STORAGE.md Section 4.1): an empty staging area
        # is not a publishable transfer, so an empty staged dir is refused here too,
        # matching the object adapter. The end-of-stream completeness check (the
        # streamed-byte-count vs. Content-Length match) lives at the data-plane HTTP
        # edge (STORAGE.md Section 8): the snapshot endpoint verifies the
        # match and aborts the staging area on a mismatch, so commit is only reached
        # for a transfer proven complete.
        async with self._refusing_pruned_staging(fs_handle, staging, expected_base):
            has_entries = await self._run_on_staging(staging, _dir_has_entries, staging)
        if not has_entries:
            # The prune empties the staging before it removes the directory, so an
            # empty staging can be that delete caught midway.
            await self._refuse_if_pruned(fs_handle, staging, expected_base)
            raise IncompleteTransferError("no staged files to publish")
        # Content-integrity gate: on top of the proven-complete byte
        # gate, walk the staged working set for structurally corrupt ``.mca`` region
        # files. Fail-closed — any corrupt region refuses the publish:
        # clean the staging area (mirroring abort) and raise. The ``current`` symlink
        # is never touched, so the prior good snapshot is retained automatically
        # (last-known-good). The single region rule set: a
        # non-4096-aligned tail is the normal on-disk shape of a 26.x world, not a
        # tear, on any source — the byte-precise check still catches realistic tears.
        async with self._refusing_pruned_staging(fs_handle, staging, expected_base):
            report = await self._run_on_staging(staging, check_working_set, staging)
        if not report.healthy:
            await self._discard_staging(staging, raise_fault=False)
            fs_handle.consumed = True
            raise IntegrityCheckError(report)
        fence: Callable[[], bool] | None = None
        if publisher_fence is not None:
            fence = functools.partial(
                _fence_from_thread, publisher_fence, asyncio.get_running_loop()
            )
        try:
            # ``_publish_and_bump`` fsyncs the staged tree before it takes the lock.
            async with self._refusing_pruned_staging(fs_handle, staging, expected_base):
                generation = await self._publish_and_bump(
                    fs_handle.community_id,
                    fs_handle.server_id,
                    staging,
                    publisher,
                    expected_base,
                    fence=fence,
                    declared_base=declared_base,
                )
        except (StaleGenerationError, MissingRegionsError, PublisherFencedError):
            # StaleGenerationError: the store advanced past the guard's base during
            # the upload window. MissingRegionsError: the staged set lost
            # regions from a dimension that still has some, checked under the
            # lock. PublisherFencedError: the fence refused the publisher
            # under the lock. Discard the staging exactly as the other
            # refusal paths do (the prior ``current`` keeps the newer/good copy, no
            # bump) and re-raise.
            await self._discard_staging(staging, raise_fault=False)
            fs_handle.consumed = True
            raise
        # Publish moved the staging dir into snapshots/; release its active-staging
        # lease so a later sweep is not blocked by a now-dead handle.
        self._release_staging(staging)
        fs_handle.consumed = True
        return generation

    @contextlib.asynccontextmanager
    async def _refusing_pruned_staging(
        self, fs_handle: _FsSnapshotHandle, staging: Path, expected_base: int | None
    ) -> AsyncIterator[None]:
        """Name a lock-free step's vanished staging as the delete that removed it.

        A ``FileNotFoundError`` from a step that reads the upload's spool or staging
        becomes :class:`PrunedStoreError` when a prune ran; any other
        missing file propagates unchanged.
        """

        try:
            yield
        except FileNotFoundError:
            await self._refuse_if_pruned(fs_handle, staging, expected_base)
            raise

    async def _refuse_if_pruned(
        self, fs_handle: _FsSnapshotHandle, staging: Path, expected_base: int | None
    ) -> None:
        """Raise :class:`PrunedStoreError` if a prune ran since ``expected_base``.

        The delete wins: whatever an in-flight step recreated under the staging is
        discarded, the staging lease is released and the handle is consumed, so the
        edge answers without an abort. ``expected_base=None`` never matches.
        """

        if expected_base is None:
            return
        pruned = await self._under_server_lock(
            fs_handle.community_id,
            fs_handle.server_id,
            functools.partial(
                self._pruned_generation,
                fs_handle.community_id,
                fs_handle.server_id,
                expected_base,
            ),
        )
        if pruned is None:
            return
        await self._discard_staging(staging, raise_fault=False)
        fs_handle.consumed = True
        raise PrunedStoreError(expected_base, pruned)

    def _pruned_generation(
        self, community_id: CommunityId, server_id: ServerId, expected_base: int
    ) -> int | None:
        """The store generation if a prune ran since ``expected_base``, else None.

        The prune signature of the commit re-check in ``_publish_and_bump``:
        the generation moved and no ``current`` symlink is left. Read
        under the server lock the prune holds for its whole run, so a prune in flight
        is observed either complete or not at all.
        """

        current = self._read_generation(self._server_root(community_id, server_id))
        if (
            current != expected_base
            and not self._current_link(community_id, server_id).is_symlink()
        ):
            return current
        return None

    async def _publish_and_bump(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        staging: Path,
        publisher: str | None,
        expected_base: int | None = None,
        *,
        fence: Callable[[], bool] | None = None,
        declared_base: int | None = None,
    ) -> int:
        """Bump the generation, publish the snapshot, return the generation.

        The generation advances on every authoritative publish that replaces
        ``current/`` — a snapshot commit (the worker pushed a new working set) and a
        backup restore (:meth:`_publish_restore`). A commit's is written once the
        staging has moved into ``snapshots/``, immediately before the replace of
        ``current`` (``on_attempt``), as a restore's and an edit's lead their
        mutation. A replace that lands, or a failure after it, never
        leaves the new world live at the old generation. A replace that fails
        leaves the prior world one generation ahead, which holders of the old one
        only hydrate again; a failed move into ``snapshots/`` bumps nothing.

        The generation and the ``publisher`` (the producing Worker's id)
        are written as ONE atomic marker: a crash between two separate writes could
        leave the previous publisher attributed to the new generation, which would
        make the publish-time guard wrongly allow that publisher's stale republish
        and wrongly refuse the real producer's lost-response retry. A single
        temp-sibling + atomic rename makes the (generation, publisher) pair
        all-or-nothing. The base the publisher declared rides in the
        same marker.

        ``expected_base`` is the commit-time stale re-check: under the
        server lock — the same lock an in-place edit takes for its bump — re-read the
        generation and refuse if it advanced past the base the pre-stream guard
        validated against. Holding the lock across the re-check, the bump, and the
        pointer flip is what closes the window: an edit cannot land between the
        re-check and the flip. ``None`` skips the re-check.

        ``fence`` is the commit's publisher fence, called under the
        lock immediately before the publish; ``False`` raises
        :class:`PublisherFencedError`.

        The lock is taken through ``_under_server_lock``, so a publish contending for
        it holds no executor thread while it waits.
        """

        # Make the staged tree's file data durable BEFORE acquiring the lock and
        # flipping current. Runs before the lock: staging is complete and
        # leased, so no concurrent writer can mutate it.
        await self._run_on_staging(staging, _fsync_tree, staging)

        server_root = self._server_root(community_id, server_id)

        def _locked() -> tuple[int, Path | None]:
            if expected_base is not None:
                current = self._read_generation(server_root)
                if current != expected_base:
                    # A moved generation with no ``current`` symlink is the
                    # unambiguous signature of a concurrent delete/prune that ran
                    # under this same lock during the upload window:
                    # every other mover (a publish, a restore, an edit) leaves the
                    # symlink in place, and only the prune advances the generation
                    # while removing it. Raise the distinct subclass so the
                    # edge names the concurrent delete instead of "generation
                    # advanced".
                    if not self._current_link(community_id, server_id).is_symlink():
                        raise PrunedStoreError(expected_base, current)
                    raise StaleGenerationError(expected_base, current)
            # Missing-region gate: compare the staged
            # region-file set against the prior ``current/`` set INSIDE the lock so
            # a concurrent publish/restore cannot flip ``current`` between the
            # prior-read and the publish. The object adapter evaluates this gate
            # inside its locked section; the fs adapter must match.
            # ``check_missing_regions`` is a sync directory-entry scan; this
            # section runs on a worker thread, so calling it directly is correct.
            try:
                prior = self._current_dir(community_id, server_id)
            except NotFoundError:
                prior = None
            if prior is not None:
                missing = check_missing_regions(staging, prior)
                if not missing.complete:
                    raise MissingRegionsError(missing)
            if fence is not None and not fence():
                raise PublisherFencedError("the publisher fence refused the publish")
            generation = self._read_generation(server_root) + 1

            def _bump(snapshot: str) -> None:
                self._write_marker(
                    server_root, generation, publisher, declared_base, snapshot
                )

            old_snapshot = self._publish(
                community_id, server_id, staging, on_attempt=_bump
            )
            return generation, old_snapshot

        generation, old_snapshot = await self._under_server_lock(
            community_id, server_id, _locked, staging=staging
        )
        await _reclaim_superseded(old_snapshot)
        return generation

    async def _publish_restore(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        staging: Path,
        report: WorkingSetReport,
        *,
        fence: ExclusionFence | None = None,
    ) -> None:
        """Publish a restored backup, bumping the generation first.

        The restore stamps the RESTORE_PUBLISHER sentinel, and bumps
        BEFORE the flip, as a commit does: no Worker holds the restored
        world, so a flip whose bump never landed would let a same-worker scratch
        with held == store skip the hydrate and boot the PRE-restore world,
        then publish it over the restore. A bump whose flip never lands only makes
        holders hydrate the prior world again.

        The missing-region gate does not run: a restore is an
        operator-chosen rollback to a complete backup, which legitimately holds
        fewer regions than the world it replaces.

        A failure once the replace of ``current`` has returned raises
        :class:`RestorePartiallyPublishedError` carrying ``report``. A replace
        that raised is settled by one read of the link: naming the restored
        snapshot it published (:class:`RestorePartiallyPublishedError`), naming
        the prior one it did not (the failure is re-raised), and anything else,
        the read failing included, raises :class:`RestorePublicationUnknownError`.
        """

        await self._run_on_staging(staging, _fsync_tree, staging)
        server_root = self._server_root(community_id, server_id)
        thread_fence = _thread_fence(fence)

        def _locked() -> Path | None:
            # The caller's exclusion fence, before the bump.
            if thread_fence is not None:
                thread_fence()
            self._bump_marker(server_root, RESTORE_PUBLISHER)
            prior = self._live_snapshot_name(server_root)
            attempted: list[str] = []
            flipped: list[bool] = []
            try:
                with _translating_io_faults():
                    return self._publish(
                        community_id,
                        server_id,
                        staging,
                        on_attempt=attempted.append,
                        on_flip=lambda: flipped.append(True),
                    )
            except Exception as exc:
                if flipped:
                    # The replace of ``current`` returned: the backup is live
                    # whatever failed after it.
                    raise RestorePartiallyPublishedError(exc, report) from exc
                if not attempted:
                    raise
                # The replace itself raised, which may still have renamed.
                try:
                    live = self._live_snapshot_name(server_root)
                except Exception:
                    raise RestorePublicationUnknownError(exc, report) from exc
                if live == attempted[0]:
                    raise RestorePartiallyPublishedError(exc, report) from exc
                if live == prior:
                    raise
                raise RestorePublicationUnknownError(exc, report) from exc

        # The move and flip run under the server lock a prune holds for its whole
        # run. The lifecycle lock that RestoreBackup and DeleteServer hold keeps a
        # server delete out of the extraction before it, and each
        # confirms it in its fence.
        old_snapshot = await self._under_server_lock(
            community_id, server_id, _locked, staging=staging
        )
        await _reclaim_superseded(old_snapshot)

    async def abort_snapshot(self, handle: SnapshotHandle) -> None:
        fs_handle = _as_fs_handle(handle)
        staging = self._staging_dir(
            fs_handle.community_id, fs_handle.server_id, fs_handle.transfer_id
        )
        await self._discard_staging(staging, raise_fault=True)
        fs_handle.consumed = True

    def _publish(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        staging: Path,
        *,
        on_attempt: Callable[[str], None] | None = None,
        on_flip: Callable[[], None] | None = None,
    ) -> Path | None:
        """The atomic-publish core (Section 4.2), driven on a worker thread.

        The caller has already made the staged tree's file data durable
        (``_fsync_tree`` in ``_publish_and_bump``).

        Steps, each followed by a failure-seam boundary so a crash at any of them
        leaves ``current`` resolving to one complete snapshot (Section 4.3):
        move staging -> ``snapshots/<id>/``; fsync ``snapshots/`` (the rename entry);
        create a temp symlink; atomically replace ``current`` with it; fsync the
        parent dir.

        The move + symlink flip are fast metadata ops (same-filesystem rename), so
        they run under the caller's per-server lock. The superseded snapshot's
        ``_rmtree`` (potentially gigabytes) is NOT done here; instead the old snapshot
        path is RETURNED so the caller reclaims it AFTER releasing the lock,
        keeping the lock's critical section short. Returns ``None`` when there
        is nothing to reclaim (first publish, or the old snapshot is still leased by
        an active hydrate reader — left for the next sweep, Section 4.3).

        ``on_attempt`` is called with the new snapshot's name immediately before
        the replace of ``current``, and ``on_flip`` once that replace has returned.
        A commit writes its generation marker in ``on_attempt``,
        so it can raise there, with nothing replaced; the moved
        snapshot is then left to the sweep. A replace that returned flipped
        ``current``, so a later failure leaves it published. One that raised may
        still have renamed (a remote filesystem such as NFS can apply a rename and
        report it failed, rename(2) BUGS), so only a read of the link can tell.
        """

        server_root = self._server_root(community_id, server_id)
        snapshots = server_root / "snapshots"
        snapshots.mkdir(parents=True, exist_ok=True)

        self._seam.reach(PublishPhase.AFTER_STAGE)

        snapshot_id = SnapshotId.new()
        snapshot_dir = snapshots / snapshot_id.value
        # Register the new snapshot before it appears under ``snapshots/`` and
        # release it once ``current`` names it, so a concurrent sweep never takes it
        # for an orphan. The sweep does not take the server lock this
        # runs under.
        self._register_publish(snapshot_dir)
        try:
            # Same-filesystem rename: staging (incoming/) and snapshots/ share
            # <root> (Section 7.1 caveat), so this is an atomic move, never a copy.
            os.replace(staging, snapshot_dir)
            # Make the rename entry durable so a crash after the flip cannot lose
            # the directory the new symlink points at.
            _fsync_dir(snapshots)

            self._seam.reach(PublishPhase.AFTER_MOVE)

            link = server_root / "current"
            old_snapshot_name = self._live_snapshot_name(server_root)
            # New symlink at a temp name in the *same* directory, then atomic rename
            # over ``current`` (Section 4.2). The target is relative so the tree is
            # relocatable.
            tmp_link = server_root / f".current.{uuid.uuid4().hex}"
            os.symlink(os.path.join("snapshots", snapshot_id.value), tmp_link)
            if on_attempt is not None:
                on_attempt(snapshot_id.value)
            os.replace(tmp_link, link)
            if on_flip is not None:
                on_flip()
        finally:
            self._release_publish(snapshot_dir)

        self._seam.reach(PublishPhase.AFTER_FLIP)

        _fsync_dir(server_root)

        self._seam.reach(PublishPhase.AFTER_FSYNC)

        if old_snapshot_name is not None and old_snapshot_name != snapshot_id.value:
            old_snapshot = snapshots / old_snapshot_name
            # An active hydrate reader still streaming the superseded snapshot holds
            # a lease on it; leave it in place (the flip already made the new one
            # authoritative) and let the next sweep/publish reclaim it once the
            # reader releases (Section 4.3).
            if not self._is_leased(old_snapshot):
                return old_snapshot
        return None

    def _marker_path(self, server_root: Path) -> Path:
        # One marker holds BOTH the generation (line 1) and the publishing Worker id
        # (line 2, optional). Writing them as a single atomic file keeps
        # the pair consistent: a crash between two separate writes could attribute the
        # PREVIOUS publisher to the NEW generation, which would make the publish-time
        # guard wrongly allow that publisher's stale republish and wrongly refuse the
        # real producer's lost-response retry. Line 3 (optional) is the base that
        # publisher declared, in the same write for the same reason.
        return server_root / "generation"

    def _read_marker(self, server_root: Path) -> GenerationStamp:
        try:
            raw = self._marker_path(server_root).read_text()
        except FileNotFoundError:
            # No marker yet: generation 0, no publisher — matching the Worker's
            # "nothing held" default so the reconciler's worker-gen < store-gen
            # comparison treats both consistently. A prune writes one even for a
            # server that never published.
            return GenerationStamp(0)
        return _parse_generation_marker(raw)

    def _read_generation(self, server_root: Path) -> int:
        return self._read_marker(server_root).generation

    def _read_publisher(self, server_root: Path) -> str | None:
        # The publisher recorded for the latest write: a Worker id or an API
        # sentinel. Absent (never published, or a None publisher) -> no claim, so
        # the stale-generation guard cannot prove a foreign publisher.
        return self._read_marker(server_root).publisher

    def _write_marker(
        self,
        server_root: Path,
        generation: int,
        publisher: str | None,
        base: int | None = None,
        snapshot: str | None = None,
    ) -> None:
        # Generation on line 1, publisher on line 2 (omitted when None — a publish
        # that named no Worker, or a prune — so a stale read can never wrongly
        # attribute current to a foreign Worker), the declared base on line 3, and
        # on line 4 the snapshot a commit is about to flip ``current`` to.
        # Temp-sibling + fsync + atomic rename makes the marker all-or-nothing.
        body = _format_generation_marker(generation, publisher, base, snapshot)
        path = self._marker_path(server_root)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(server_root), prefix=".generation.", suffix=".tmp"
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w") as out:
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
            _fsync_dir(server_root)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _bump_marker(self, server_root: Path, publisher: str | None) -> None:
        """Bump the generation in place and stamp ``publisher``.

        An authoritative file edit (``write_file`` / ``delete_file`` / ``delete_dir``
        / ``make_dir`` / ``rename_file`` / ``rename_dir``) mutates ``current/``
        directly rather than flipping a fresh
        snapshot, but it still replaces the published world, so it MUST advance the
        generation exactly like ``_publish_and_bump`` does. Otherwise a same-worker
        scratch with held == store would skip the post-edit hydrate and boot
        the PRE-edit world, and a snapshot from that scratch (same publisher, base
        == current) would pass the publish-time guard and clobber the edits. The
        bump has the commit refuse an upload already in flight, and the
        API_EDIT_PUBLISHER sentinel has the guard refuse a later publish on the
        older base, unless its Worker is the assigned one and does not await a
        hydrate.
        """

        generation = self._read_generation(server_root) + 1
        self._write_marker(server_root, generation, publisher)

    async def put_jar(self, stream: ByteStream) -> JarKey:
        jars = self._jars_dir()
        await asyncio.to_thread(jars.mkdir, parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        # Stage to a temp file in the jars dir, hashing as we go, then atomically
        # rename to <sha256>.jar. Identical bytes land on the same name (idempotent).
        tmp = await _create_spool(".jar.", ".tmp", jars)
        try:
            async with _writing_off_loop(tmp) as out:
                async for chunk in stream:
                    hasher.update(chunk)
                    await out.write(chunk)
                await out.sync()
            key = JarKey(hasher.hexdigest())
            await asyncio.to_thread(os.replace, tmp, self._jar_path(key))
        except BaseException:
            await _discard_spool(tmp, raise_fault=False)
            raise
        return key

    async def has_jar(self, key: JarKey) -> bool:
        return await asyncio.to_thread(self._jar_path(key).is_file)

    def open_jar(self, key: JarKey) -> ByteStream:
        return _file_stream(
            self._jar_path(key), not_found=f"jar not found: {key.sha256}"
        )

    async def jar_pool_stats(self) -> JarPoolStats:
        return await asyncio.to_thread(self._jar_pool_stats)

    def _jar_pool_stats(self) -> JarPoolStats:
        jars = self._jars_dir()
        if not jars.is_dir():
            return JarPoolStats(count=0, total_bytes=0)
        # One directory of content-addressed ``<sha256>.jar`` files; the temp-stage
        # files put_jar leaves on failure are named ``.jar.*.tmp`` and excluded.
        count = 0
        total = 0
        for entry in jars.iterdir():
            if entry.suffix == ".jar" and entry.is_file():
                count += 1
                total += entry.stat().st_size
        return JarPoolStats(count=count, total_bytes=total)

    async def list_jars(self) -> list[JarPoolEntry]:
        return await asyncio.to_thread(self._list_jars)

    def _list_jars(self) -> list[JarPoolEntry]:
        jars = self._jars_dir()
        if not jars.is_dir():
            return []
        # Same content-addressed ``<sha256>.jar`` namespace jar_pool_stats scans;
        # here each entry also carries its size and mtime (the GC safety window).
        # The ``.jar.*.tmp`` stage files are excluded by the ``.jar`` suffix.
        entries: list[JarPoolEntry] = []
        for entry in jars.iterdir():
            if entry.suffix != ".jar" or not entry.is_file():
                continue
            stat = entry.stat()
            entries.append(
                JarPoolEntry(
                    key=JarKey(entry.stem),
                    size_bytes=stat.st_size,
                    modified_at=dt.datetime.fromtimestamp(stat.st_mtime, tz=dt.UTC),
                )
            )
        return entries

    async def delete_jar(self, key: JarKey) -> None:
        try:
            await asyncio.to_thread(self._jar_path(key).unlink, missing_ok=True)
        except OSError as exc:
            # A gone store, not this JAR: the GC ends its pass.
            if exc.errno in _STORE_UNREACHABLE_ERRNOS:
                _log_io_fault(exc.errno, exc)
                raise StorageUnreachableError("fs storage unreachable") from exc
            raise

    async def create_backup_from_current(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey | None = None,
    ) -> BackupKey:
        # Lease the live snapshot for the duration of the integrity walk + pack so a
        # concurrent publish cannot reclaim it mid-operation.
        current, release = await _acquire_off_loop(
            _release_orphaned_lease, self._lease_current, community_id, server_id
        )
        try:
            # Content-integrity gate: never archive a known-corrupt
            # world. Walk the authoritative ``current/`` working set for structurally
            # corrupt ``.mca`` region files BEFORE writing the archive;
            # any corrupt region refuses the backup and no ``.tar.gz`` is written
            # (fail-closed). The single region rule set tolerates
            # ``current/``'s legitimate unpadded (live-format) tail — its content was
            # already gated at publish — while still catching realistic tears.
            report = await self._read_leased(current, check_working_set, current)
            if not report.healthy:
                raise IntegrityCheckError(report)
            backups = self._server_root(community_id, server_id) / "backups"
            await asyncio.to_thread(backups.mkdir, parents=True, exist_ok=True)
            if key is None:
                key = BackupKey(uuid.uuid4().hex)
            archive = backups / f"{key.value}.tar.gz"
            # A cancel does not stop the pack's thread, which goes on to rename the
            # archive into place; the reclaim deletes it once that thread finishes.
            await self._read_leased(
                current,
                self._write_backup_archive,
                current,
                archive,
                self._max_restore_bytes,
                self._max_backup_entries,
                reclaim=_unlink_orphaned_archive,
            )
            return key
        finally:
            release()

    @staticmethod
    def _write_backup_archive(
        source: Path, archive: Path, max_bytes: int, max_entries: int
    ) -> Path:
        # Crash-safe archive write: pack ``source`` into a temp sibling in the same
        # directory, fsync the tar's data blocks, atomically rename it into place,
        # then fsync the directory. A power cut mid-pack leaves
        # only a ``.backup.*.tmp`` spool — never a torn ``<key>.tar.gz`` listed as a
        # normal backup. Mirrors ``put_backup`` (the upload path) and
        # ``prune_to_final_snapshot`` (the final-archive path). Returns ``archive``
        # for the reclaim of a cancelled create.
        fd, tmp_name = tempfile.mkstemp(
            dir=str(archive.parent), prefix=".backup.", suffix=".tmp"
        )
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            _write_tar_gz(source, tmp, max_bytes, max_entries)
            tmp_fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)
            os.replace(tmp, archive)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        _fsync_dir(archive.parent)
        return archive

    async def list_backups(
        self, community_id: CommunityId, server_id: ServerId
    ) -> list[BackupKey]:
        backups = self._server_root(community_id, server_id) / "backups"
        if not await asyncio.to_thread(backups.is_dir):
            return []
        names = await asyncio.to_thread(
            lambda: sorted(p.name for p in backups.iterdir())
        )
        return [
            BackupKey(name[: -len(".tar.gz")])
            for name in names
            if name.endswith(".tar.gz")
        ]

    async def list_backup_entries(
        self, community_id: CommunityId, server_id: ServerId
    ) -> list[BackupEntry]:
        backups = self._server_root(community_id, server_id) / "backups"
        return await asyncio.to_thread(_list_backup_entries, backups)

    async def record_kept_backup(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey | None
    ) -> None:
        server_root = self._server_root(community_id, server_id)
        await asyncio.to_thread(
            _write_kept_backup, server_root, _format_kept_backup(key)
        )

    async def list_stored_servers(self) -> list[StoredServer]:
        return await asyncio.to_thread(_list_stored_servers, self._root / "communities")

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
        archive = (
            self._server_root(community_id, server_id)
            / "backups"
            / f"{key.value}.tar.gz"
        )
        if not await asyncio.to_thread(archive.is_file):
            raise NotFoundError(f"backup not found: {key.value}")
        # Stage the extracted archive into incoming/restore-<id>/, then publish it
        # through the same atomic path as a snapshot (Section 4.1).
        staging = (
            self._server_root(community_id, server_id)
            / "incoming"
            / f"restore-{key.value}-{uuid.uuid4().hex}"
        )
        # A restore stages under incoming/ exactly like a snapshot, so pin it with
        # the same active-staging lease, before it exists, for the life of the
        # operation.
        self._register_staging(staging)
        try:
            await asyncio.to_thread(staging.mkdir, parents=True, exist_ok=False)
            dropped = await self._run_on_staging(
                staging, _extract_tar_gz_into, archive, staging, self._max_restore_bytes
            )
            _warn_dropped_reserved_members(dropped, key)
            # Restore-direction integrity gate: walk the extracted
            # staging for structurally corrupt ``.mca`` region files
            # BEFORE publishing it into ``current``. A backup the create gate did
            # not check, such as an uploaded one, may carry corruption that would
            # re-poison ``current`` on restore. By default (``force=False``) a corrupt
            # staging is refused: clean it (mirroring abort) and raise so the prior
            # ``current`` is left untouched (last-known-good). With
            # ``force=True`` the operator override publishes anyway (better a
            # deliberate corrupt restore than no restore). The report is
            # returned either way so the use case can quarantine + audit a forced
            # corrupt restore; the adapter stays filesystem-only and never touches
            # the DB. The single region rule set: the archive may hold a
            # legitimate live-format (unpadded) set — its content was gated when that
            # snapshot published — so the restore gate tolerates the unpadded tail while
            # still catching realistic tears.
            report = await self._run_on_staging(staging, check_working_set, staging)
            if not report.healthy and not force:
                raise IntegrityCheckError(report)
            if check_properties is not None:
                # The caller judges the root server.properties it rewrites once
                # this publishes, before anything is.
                await check_properties(
                    await self._run_on_staging(staging, _staged_properties, staging)
                )
            # Bump the generation on this authoritative publish: a
            # restore replaces ``current/`` just like a snapshot commit, so it MUST
            # advance the store generation. Otherwise a same-worker scratch with
            # held == store would skip the hydrate on the next start and boot
            # the PRE-restore world. The bump also has the commit refuse an upload
            # already in flight, and the sentinel publisher (RESTORE_PUBLISHER) has
            # the publish-time guard refuse a later publish on an older base, unless
            # its Worker is the assigned one and does not await a hydrate.
            await self._publish_restore(
                community_id, server_id, staging, report, fence=fence
            )
        except BaseException:
            await self._discard_staging(staging, raise_fault=False)
            raise
        self._release_staging(staging)
        return report

    async def check_backup_health(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> WorkingSetReport:
        # One-shot fsck of an existing backup. Extract the archive into
        # a throwaway staging in local temp under the decompressed-byte cap (the
        # restore path's extractor), walk it for structurally corrupt ``.mca``
        # files, then remove the staging. Read-only: it never publishes and never
        # touches ``current`` — only the WorkingSetReport is returned, so the caller
        # persists the verdict (HEALTHY/QUARANTINED) in the DB. Re-running yields
        # the same report (no on-disk state drifts).
        archive = self._backup_path(community_id, server_id, key)
        if not await asyncio.to_thread(archive.is_file):
            raise NotFoundError(f"backup not found: {key.value}")
        # Not under the store's incoming/: the integrity-sweep CLI
        # runs this beside the API, whose sweep pins only its own process's staging
        # there and would remove this one mid-walk, so the regions not yet read
        # would count as absent. No sweep reaches local temp, so nothing pins it.
        staging = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix=".fsck."))
        try:
            await self._run_on_staging(
                staging, _extract_tar_gz_into, archive, staging, self._max_restore_bytes
            )
            # The single region rule set: a backup created from an
            # unpadded ``current/`` is itself live-format, so the fsck tolerates the
            # unpadded tail or it would falsely quarantine a healthy backup;
            # realistic torn shapes (location entry at/past EOF, truncation severing a
            # referenced chunk) stay caught by the byte-precise check.
            return await self._run_on_staging(staging, check_working_set, staging)
        finally:
            await self._discard_staging(staging, raise_fault=True)

    async def current_generation(
        self, community_id: CommunityId, server_id: ServerId
    ) -> int:
        # Read the counter ``commit_snapshot`` bumps. A server with no counter
        # file -> generation 0. A prune writes one even for a server that never
        # published.
        server_root = self._server_root(community_id, server_id)
        return await asyncio.to_thread(self._read_generation, server_root)

    async def settled_generation(
        self, community_id: CommunityId, server_id: ServerId
    ) -> int:
        server_root = self._server_root(community_id, server_id)
        return await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(self._read_generation, server_root),
        )

    async def settled_stamp(
        self, community_id: CommunityId, server_id: ServerId
    ) -> GenerationStamp:
        server_root = self._server_root(community_id, server_id)

        def _read() -> GenerationStamp:
            stamp = self._read_marker(server_root)
            live = self._live_snapshot_name(server_root)
            return dataclasses.replace(
                stamp, flipped=stamp.snapshot is not None and stamp.snapshot == live
            )

        return await self._under_server_lock(community_id, server_id, _read)

    async def current_publisher(
        self, community_id: CommunityId, server_id: ServerId
    ) -> str | None:
        # Read the publisher the marker records: a Worker id or an API sentinel.
        server_root = self._server_root(community_id, server_id)
        return await asyncio.to_thread(self._read_publisher, server_root)

    async def check_current_health(
        self, community_id: CommunityId, server_id: ServerId
    ) -> WorkingSetReport:
        # One-shot fsck of the on-disk authoritative snapshot. Lease the
        # snapshot so a concurrent publish in this process cannot reclaim it
        # mid-walk.
        #
        # The lease is in process, so a publish in another process can:
        # the API's, while the integrity-sweep CLI walks. The walk then
        # fails on a vanished file, or skips the files not yet read. So once the
        # walk ends, or fails with an OSError, ``current`` is read again. Naming the
        # walked snapshot, the outcome stands: snapshot ids are fresh, and a publish
        # reclaims only a snapshot it flipped ``current`` away from. Moved, the new
        # ``current`` is walked. Gone, NotFoundError is raised as for a server never
        # published: a delete's prune unlinks ``current`` before it removes trees.
        # There is no retry cap: each retry needs another publish of this server
        # within one walk, and a walk reads only region headers.
        #
        # Read-only: it never mutates ``current``. Raises NotFoundError if nothing is
        # published. The single region rule set tolerates a published
        # snapshot's legitimate unpadded tail or the sweep would falsely quarantine a
        # healthy live-format snapshot.
        while True:
            current, release = await _acquire_off_loop(
                _release_orphaned_lease, self._lease_current, community_id, server_id
            )
            try:
                try:
                    report = await self._read_leased(
                        current, check_working_set, current
                    )
                except OSError:
                    if await self._still_current(community_id, server_id, current):
                        raise
                else:
                    if await self._still_current(community_id, server_id, current):
                        return report
            finally:
                release()

    async def _still_current(
        self, community_id: CommunityId, server_id: ServerId, snapshot: Path
    ) -> bool:
        """Whether ``current`` names ``snapshot``; NotFoundError if it names none."""

        live = await asyncio.to_thread(self._current_dir, community_id, server_id)
        return live == snapshot

    async def prune_to_final_snapshot(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        *,
        fence: ExclusionFence | None = None,
    ) -> None:
        # The DeleteServer reclaim path: pack ``current/`` into a single
        # retained ``final.tar.gz`` at the server root, then drop the working-set
        # tree. Backups are pruned by the caller and are left untouched here.
        # Hold the per-server lock for the entire prune: this
        # serializes against ``_publish_and_bump`` (commit_snapshot) which takes
        # the same lock, so a late commit cannot land while the prune is removing
        # the working-set tree and advancing the generation marker.
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(
                self._prune_to_final_snapshot_inner,
                community_id,
                server_id,
                _thread_fence(fence),
            ),
        )

    def _prune_to_final_snapshot_inner(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        fence: Callable[[], None] | None = None,
    ) -> None:
        server_root = self._server_root(community_id, server_id)
        # Sweep any ``.final.*.tmp`` left by an earlier crash mid-pack (the
        # BaseException cleanup never ran), mirroring the tmp hygiene the publish
        # path applies to its staging dirs. Keeps a crash-loop from leaking spools.
        # This runs on every prune, not in ``sweep()``, and reclaims every such
        # spool regardless of age: none can belong to a live prune.
        # Only a prune writes them, each holds the in-process server lock for its
        # whole run, pack included, and the API is a single process. This prune's
        # own spool is only created below. An age threshold here would leak a young
        # leftover forever once a retried delete succeeds, since nothing else globs
        # the server root for these.
        if server_root.is_dir():
            for stale in server_root.glob(".final.*.tmp"):
                stale.unlink(missing_ok=True)
        try:
            current = self._current_dir(community_id, server_id)
        except NotFoundError:
            # No live ``current`` symlink: nothing to pack. This is also the
            # branch a retried delete lands in (the symlink is unlinked the instant
            # final.tar.gz is durable, below), so it must never re-pack — it only GCs
            # any leftover working-set tree, leaving exactly backups/ + the (possibly
            # already-written) final archive + the generation marker. The marker is
            # KEPT: removing it would lower the generation.
            #
            # It is ADVANCED here too, with no publisher now that
            # ``current`` is gone: a server that never published reaches this branch
            # on its first delete, and an upload whose guard read its generation must
            # still fail the commit re-check, or that first publish lands on a server
            # being deleted. A retry advances it again, which never lowers it.
            #
            # The caller's exclusion fence comes first.
            if fence is not None:
                fence()
            for sub in ("snapshots", "incoming"):
                _rmtree(server_root / sub)
            _remove_tree(server_root / "versions")
            _rmtree(server_root / "current")
            server_root.mkdir(parents=True, exist_ok=True)
            self._bump_marker(server_root, None)
            return
        # Pack to a temp sibling first, then atomically rename into place: the tree
        # is removed ONLY after a complete final.tar.gz exists, so a pack failure
        # leaves the working set intact and the error propagates (fail-closed).
        final = server_root / "final.tar.gz"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(server_root), prefix=".final.", suffix=".tmp"
        )
        os.close(fd)
        tmp = Path(tmp_name)
        member: str | None = None

        def _packing(name: str) -> None:
            nonlocal member
            member = name

        try:
            try:
                _write_tar_gz(current, tmp, on_member=_packing)
            except Exception as exc:
                # The delete refuses until the pack succeeds, and a file it cannot
                # read keeps refusing it: the log names the file. This line names
                # the fault too, so a fault the Port would log as it translates it is
                # translated here.
                _LOG.warning(
                    "packing the final snapshot of a server being deleted stopped "
                    "at %r: %s; its working set is kept",
                    member,
                    exc,
                    extra={"server_id": str(server_id.value)},
                )
                if isinstance(exc, OSError) and exc.errno in _STORE_UNAVAILABLE_ERRNOS:
                    raise StorageUnavailableError("fs storage unavailable") from exc
                raise
            # Make final.tar.gz durable BEFORE the ``current`` unlink below destroys
            # the only re-packable source: fsync the tar's data blocks (the tmp file)
            # before the rename, then fsync server_root after it. Without this, a power
            # cut could commit the unlink/GC (journaled metadata) while the tar's data
            # blocks were never flushed — a retried prune would find the marker gone,
            # take the GC-only branch, finish reclaiming the tree, and leave a
            # torn/empty final with no source: latest state lost. Mirrors
            # put_backup's tmp fsync and commit_snapshot's dir fsync.
            tmp_fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)
            os.replace(tmp, final)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        _fsync_dir(server_root)
        # The caller's exclusion fence, after the slow pack and before
        # the first write that removes or advances anything: a refusal leaves a
        # prune that failed after its pack.
        if fence is not None:
            fence()
        # Advance the generation BEFORE ``current`` goes: this is where
        # the prune guarantees it never lowers the store generation. DeleteServer
        # commits the row delete only AFTER this prune, so a failed commit leaves a
        # live row on this store; had the marker gone, its generation would read 0 and
        # the next publish would mint one at or below what a Worker still holds, whose
        # start would then skip the hydrate and boot that stale scratch. Advancing it,
        # rather than carrying it forward unchanged, also keeps a late commit whose
        # guard read the pre-prune generation failing its re-check, since
        # the prune replaced the published world. Bumped before the unlink so a crash
        # between the two re-packs and bumps again on retry (still monotonic) rather
        # than leaving a pointer-less store at the old value.
        #
        # The bump carries the current publisher forward: while ``current`` may still
        # survive (the unlink below fails, or the process dies first), the row and the
        # live working set survive too, and only that publisher claim keeps the
        # publish-time guard refusing a stale different-publisher upload — whose
        # commit re-check would otherwise pass against the advanced generation and
        # overwrite the live set. It is dropped once ``current`` is
        # gone (below).
        self._bump_marker(server_root, self._read_publisher(server_root))
        # Unlink the ``current`` symlink FIRST, the instant final.tar.gz is durable:
        # it is the one marker that says the working set is still live and re-packable.
        # A crash after this point leaves no symlink, so a retried delete raises
        # NotFoundError from ``_current_dir`` above and takes the GC-only branch — it
        # never re-packs a half-removed snapshot tree over the good final.tar.gz.
        _rmtree(server_root / "current")
        # The final archive is durable and ``current`` is gone; reclaim the unpacked
        # working-set tree. The generation marker stays (see the bump above). The
        # sweep reclaims what is left of ``snapshots/`` and ``incoming/``, but
        # nothing sweeps ``versions/``: a removal of it that fails raises, so the
        # caller's retry, which takes the branch above, removes what is left.
        for sub in ("snapshots", "incoming"):
            _rmtree(server_root / sub)
        _remove_tree(server_root / "versions")
        self._drop_publisher(server_root)

    def _drop_publisher(self, server_root: Path) -> None:
        """Clear the marker's publisher claim once a prune removed ``current``.

        No Worker produced the pruned (empty) store, so a surviving row's next
        publish — whose base is the 0 an empty hydrate reports — must not be refused
        as a different-publisher stale publish. The generation is rewritten
        unchanged, never lowered. A no-op when no claim is recorded.
        """

        stamp = self._read_marker(server_root)
        if stamp.publisher is not None:
            self._write_marker(server_root, stamp.generation, None)

    async def delete_backup(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> None:
        archive = self._backup_path(community_id, server_id, key)
        await asyncio.to_thread(archive.unlink, missing_ok=True)

    def _backup_path(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> Path:
        return (
            self._server_root(community_id, server_id)
            / "backups"
            / f"{key.value}.tar.gz"
        )

    def open_backup(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        key: BackupKey,
        *,
        byte_range: tuple[int, int] | None = None,
    ) -> ByteStream:
        # Stream the stored archive bytes verbatim (no recompression): the file is
        # already a self-contained tar.gz. A byte_range seeks to its
        # first position rather than discarding a prefix. The stream
        # opens the archive on its first iteration and reports the miss itself, so
        # an unknown key and a delete racing the open take the same NotFoundError
        # path.
        archive = self._backup_path(community_id, server_id, key)
        return _file_stream(
            archive, byte_range, not_found=f"backup not found: {key.value}"
        )

    async def put_backup(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        stream: ByteStream,
        key: BackupKey | None = None,
    ) -> BackupKey:
        # Store the uploaded archive bytes verbatim under the provided (or fresh) key
        # (the caller already validated the archive). Stage to a temp file in
        # backups/, then atomically rename to <key>.tar.gz so a partial upload never
        # appears as a listable backup. fsync the directory after the
        # rename so the rename itself is durable — mirrors
        # create_backup_from_current.
        backups = self._server_root(community_id, server_id) / "backups"
        await asyncio.to_thread(backups.mkdir, parents=True, exist_ok=True)
        if key is None:
            key = BackupKey(uuid.uuid4().hex)
        tmp = await _create_spool(".backup.", ".tmp", backups)
        try:
            async with _writing_off_loop(tmp) as out:
                async for chunk in stream:
                    await out.write(chunk)
                await out.sync()
            await asyncio.to_thread(
                os.replace, tmp, self._backup_path(community_id, server_id, key)
            )
        except BaseException:
            await _discard_spool(tmp, raise_fault=False)
            raise
        await asyncio.to_thread(_fsync_dir, backups)
        return key

    async def backup_size(
        self, community_id: CommunityId, server_id: ServerId, key: BackupKey
    ) -> int:
        # The open IS the existence check: an ``is_file()`` pre-check
        # plus a separate ``stat`` would leave a window in which a concurrent
        # ``delete_backup`` made the stat raise a bare ``FileNotFoundError``, which
        # the servers-side seam does not translate (it translates
        # :class:`NotFoundError` only). This is also what ``open_backup`` resolves
        # the archive with, so a ranged download and the size it resolves its range
        # against cannot disagree about whether the archive exists.
        archive = self._backup_path(community_id, server_id, key)
        return await asyncio.to_thread(
            _size_of_readable, archive, f"backup not found: {key.value}"
        )

    async def read_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        return await asyncio.to_thread(
            self._read_file, community_id, server_id, rel_path, max_bytes
        )

    def _read_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        max_bytes: int | None,
    ) -> bytes:
        # Resolve and lease the live snapshot so a concurrent publish's post-flip
        # GC cannot delete the snapshot between resolve and read,
        # mirroring open_file_stream's lease discipline. The lease protects the
        # snapshot DIRECTORY, not the files in it, so locating the file is left to
        # the open rather than pre-checked here -- exactly as
        # open_file_stream does it, which is what keeps the two paths' answers
        # identical.
        current, release = self._lease_current(community_id, server_id)
        try:
            target = self._safe_read_target(current, rel_path)
            with _open_readable_sync(
                target, f"file not found: {rel_path.value!r}"
            ) as handle:
                return _read_whole(handle, max_bytes, rel_path.value)
        finally:
            release()

    def open_file_stream(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> ByteStream:
        # The per-file analogue of open_hydrate_source: the live
        # snapshot is resolved and leased on the FIRST iteration, not at open
        # time, so a stream opened but never consumed never pins a snapshot, and
        # the leased snapshot is exactly the one the file is read out of (Section
        # 4.3). The lease protects the snapshot dir from a
        # concurrent publish/sweep for the whole duration of a large read -- but
        # not the file itself (delete_file unlinks in place), so locating the
        # file is left to the open rather than pre-checked here.
        # The open runs in the same job as the lease, so a cancelled stream's
        # still-running open stays leased until it finishes.
        def _open() -> tuple[io.BufferedReader, Callable[[], None]]:
            current, release = self._lease_current(community_id, server_id)
            try:
                target = self._safe_read_target(current, rel_path)
                handle = _open_readable_sync(
                    target, f"file not found: {rel_path.value!r}"
                )
            except BaseException:
                release()
                raise
            return handle, release

        return _leased_file_stream(
            functools.partial(_acquire_off_loop, _close_orphaned_read, _open)
        )

    async def list_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> list[DirEntry]:
        return await asyncio.to_thread(
            self._list_dir, community_id, server_id, rel_path
        )

    def _list_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> list[DirEntry]:
        # A never-snapshotted server has an empty working set, not a missing one:
        # list it as empty rather than raising, mirroring the data
        # plane's JAR-only hydrate posture for the unpublished state.
        if not self._current_link(community_id, server_id).is_symlink():
            return []
        # Lease the live snapshot so a concurrent publish's post-flip GC cannot
        # delete the snapshot between resolve and iterdir/stat,
        # mirroring open_file_stream's lease discipline. The lease does not hold
        # the subtrees inside the snapshot, so the listing itself is the existence
        # check rather than an ``is_dir()`` pre-check.
        current, release = self._lease_current(community_id, server_id)
        try:
            target = self._safe_read_target(current, rel_path)
            return _list_entries(target, f"directory not found: {rel_path.value!r}")
        finally:
            release()

    async def subtree_extent(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        max_depth: int,
    ) -> SubtreeExtent:
        return await asyncio.to_thread(
            self._subtree_extent, community_id, server_id, rel_path, max_depth
        )

    def _subtree_extent(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        max_depth: int,
    ) -> SubtreeExtent:
        not_found = f"directory not found: {rel_path.value!r}"
        if not self._current_link(community_id, server_id).is_symlink():
            if rel_path.parts:
                raise NotFoundError(not_found)
            return SubtreeExtent(depth=0, longest=0)
        # Leased like a listing, and resolved as one: only ``rel_path`` is.
        current, release = self._lease_current(community_id, server_id)
        try:
            target = self._safe_read_target(current, rel_path)
            # The adapter's one errno posture: a transient fault
            # below the directory is the retryable storage type, and a standing
            # one (EACCES on a mode-000 directory, say) stays the error it is, as
            # it does when the same directory is listed, read or made into.
            with _translating_io_faults():
                return _measure_subtree(target, not_found, max_depth)
        finally:
            release()

    async def path_exists(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> bool:
        return await asyncio.to_thread(
            self._path_exists, community_id, server_id, rel_path
        )

    def _path_exists(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> bool:
        # Nothing is published, so nothing occupies any name but the root itself.
        if not self._current_link(community_id, server_id).is_symlink():
            return not rel_path.parts
        # Lease the live snapshot for the same reason every other read does: a
        # concurrent publish's post-flip GC must not delete the snapshot between
        # resolve and probe.
        current, release = self._lease_current(community_id, server_id)
        try:
            # Containment FIRST: a path escaping the
            # root is refused rather than answered, exactly as a read refuses it.
            # The same resolve then refuses an intermediate symlink, as a read
            # does. Never-clobber is
            # preserved by the rename's own resolve refusing the same path rather
            # than by an answer here.
            self._safe_target(current, rel_path)
            # ``lstat`` of the UNRESOLVED join, which is what makes this the
            # question a rename destination asks: the LEAF is described as ITSELF --
            # a symlink occupies its name whatever it points at, and a dangling one
            # does too. It ANSWERS for every path
            # a client can ask for: a component past NAME_MAX is False, not an
            # ENAMETOOLONG, and so is a name below a file (ENOTDIR) or
            # below a link loop (ELOOP). Any other error says nothing about the name
            # and is raised, which ``os.path.lexists`` would not do.
            try:
                os.lstat(current.joinpath(*rel_path.parts))
            except OSError as exc:
                if exc.errno in _NOT_A_READABLE_FILE:
                    return False
                raise
            return True
        finally:
            release()

    def open_working_set_view(
        self, community_id: CommunityId, server_id: ServerId
    ) -> contextlib.AbstractAsyncContextManager[WorkingSetView]:
        return _FsWorkingSetView(self, community_id, server_id)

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
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(
                self._write_file,
                community_id,
                server_id,
                rel_path,
                data,
                origin,
                keep_version,
            ),
        )

    def _write_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        data: bytes | BinaryIO,
        origin: VersionOrigin | None,
        keep_version: bool,
    ) -> None:
        # The working-set root (an empty rel_path, e.g. the file route's default
        # ``path="."``) names a directory, not a file. Writing it would target the
        # live snapshot directory itself and the atomic rename onto a directory
        # raises IsADirectoryError; refuse it as an invalid path instead.
        if not rel_path.parts:
            raise PathTraversalError("rel_path must name a file, not the root")
        # Resolve ``current`` and run every precondition that depends on it INSIDE
        # the server lock: the symlink and the snapshot dir it
        # names are a concurrent commit's mutation targets, so resolving them outside
        # the lock would pin a snapshot dir that the commit then flips away and
        # ``_rmtree``s -- the edit would write into the dead tree, succeed, and bump
        # the generation, silently losing the edit. This is the same lock a snapshot
        # commit takes for its re-check + publish + bump, so a concurrent commit
        # cannot read a pre-edit generation and clobber this edit during its upload
        # window.
        # A never-snapshotted server has no live snapshot to edit in place. This
        # check reads ``current`` and so must be under the lock too: a
        # first-snapshot commit must not flip ``current`` between the
        # check and ``_publish_initial``'s own flip. Initialize the first
        # published version containing just this file through the same
        # atomic-publish path a snapshot uses: stage the file into an incoming/
        # dir, then flip ``current`` onto it.
        if not self._current_link(community_id, server_id).is_symlink():
            # The write is a DESTINATION mutation even on the first-publish path,
            # so an over-long name is the same 422 as below.
            with _dest_mutation_errnos(rel_path):
                self._publish_initial(community_id, server_id, rel_path, data)
            return
        current = self._current_dir(community_id, server_id)
        target = self._safe_target(current, rel_path)
        # A leaf symlink is refused, never followed: a write must
        # not edit the target the link points at, nor materialize a dangling
        # link's target. Checked before the is_dir probe below, which follows it.
        if _is_symlink(target):
            raise SymlinkRefusedError(f"rel_path {rel_path.value!r} is a symlink")
        # Translate the raw fs errnos this destination mutation can raise into
        # the modelled storage outcomes: an over-long name is a 422
        # (NameTooLongError), a non-directory blocking the parent is a 409
        # (PathOccupiedError). The ``is_dir`` probe is inside the block because it
        # is what raises ENAMETOOLONG for an over-long leaf.
        with _dest_mutation_errnos(rel_path):
            # Refuse to overwrite a directory with file bytes: the
            # atomic rename onto an existing directory raises IsADirectoryError, so
            # reject it as an invalid path rather than crashing.
            if target.is_dir():
                raise PathIsADirectoryError(
                    f"rel_path names a directory, not a file: {rel_path.value!r}"
                )
            # Capture the prior version BEFORE overwriting (Section 4.4/5), so a
            # crash mid-write leaves both the old content and the retained version
            # consistent.
            versions = self._versions_dir(community_id, server_id, rel_path)
            captured = keep_version and target.is_file()
            if captured:
                self._keep_prior_version(
                    community_id, server_id, rel_path, target, origin
                )
            else:
                self._pending_versions.pop(versions, None)
            self._seam.reach(PublishPhase.AFTER_VERSION_CAPTURE)
            target.parent.mkdir(parents=True, exist_ok=True)
            # Bump the generation on this authoritative edit: an
            # in-place write replaces the published world just like a
            # snapshot/restore, so it advances the store generation and stamps the
            # API_EDIT_PUBLISHER sentinel. Bumped BEFORE the write: a
            # failure after the rename may leave the new bytes live, and they must
            # never be live at the old generation.
            self._bump_marker(
                self._server_root(community_id, server_id), API_EDIT_PUBLISHER
            )
            self._atomic_write(community_id, server_id, target, data)
            # Succeeded: the version it kept records a change that landed.
            self._pending_versions.pop(versions, None)
        if captured:
            self._prune_after_edit(community_id, server_id, rel_path)

    def _publish_initial(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        data: bytes | BinaryIO,
    ) -> None:
        """Publish the first version of a never-snapshotted server.

        Stage just ``rel_path`` into a fresh ``incoming/`` dir, then publish it
        through :meth:`_publish` — the same symlink-flip path a snapshot commit
        uses. The staging dir is pinned with an active-staging lease for the life
        of the operation so a concurrent sweep does not reclaim it.

        The CALLER (``_write_file``) already runs under the per-server lock --
        ``write_file`` took the lock before the never-snapshotted check that
        routes here, so the flip below cannot interleave with a concurrent commit's
        re-check and the lock is NOT re-acquired here (``threading.Lock`` is not
        reentrant).
        """

        staging = self._staging_dir(community_id, server_id, uuid.uuid4().hex)
        self._register_staging(staging)
        try:
            staging.mkdir(parents=True, exist_ok=False)
            target = staging.joinpath(*rel_path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(community_id, server_id, target, data)
            # The first published version of a never-snapshotted server is still an
            # authoritative edit: bump past generation 0 and stamp the
            # API_EDIT_PUBLISHER sentinel so the same staleness reasoning applies.
            # Bumped BEFORE the flip, as every edit is.
            self._bump_marker(
                self._server_root(community_id, server_id), API_EDIT_PUBLISHER
            )
            # First publish of a never-snapshotted server: there is no prior snapshot
            # to reclaim, so ``_publish`` returns ``None`` here.
            self._publish(community_id, server_id, staging)
        except BaseException:
            _rmtree(staging)
            raise
        finally:
            self._release_staging(staging)

    async def delete_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        *,
        origin: VersionOrigin | None = None,
        keep_version: bool = True,
    ) -> None:
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(
                self._delete_file,
                community_id,
                server_id,
                rel_path,
                origin,
                keep_version,
            ),
        )

    def _delete_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        origin: VersionOrigin | None,
        keep_version: bool,
    ) -> None:
        # Resolve ``current`` and check the precondition INSIDE the server lock:
        # the resolved snapshot dir is a concurrent commit's
        # flip+``_rmtree`` target, so resolving it outside the lock would delete
        # from -- and bump over -- a dead tree. Same lock the commit's re-check
        # takes.
        current = self._current_dir(community_id, server_id)
        target = self._safe_target(current, rel_path)
        versions = self._versions_dir(community_id, server_id, rel_path)
        # A leaf symlink is the one mutation a link supports besides listing:
        # unlink the LINK dirent itself -- working, dangling and
        # looping alike -- never the target it points at. No version is
        # captured: a link has no Port-readable content to retain (the read
        # refuses it), so rollback is asymmetric here (see the Port docs).
        # Checked before ``_existing_file``, which follows the link.
        if _is_symlink(target):
            self._pending_versions.pop(versions, None)
            # Bumped before the unlink, as every edit is.
            self._bump_marker(
                self._server_root(community_id, server_id), API_EDIT_PUBLISHER
            )
            target.unlink()
            _fsync_dir(target.parent)
            return
        # The path is a SOURCE, so an over-long name is a miss like a read's:
        # ``_existing_file`` answers False rather than raising
        # ENAMETOOLONG, so it takes the not-found path below instead of a 500.
        if not _existing_file(target):
            self._pending_versions.pop(versions, None)
            raise NotFoundError(f"file not found: {rel_path.value!r}")
        # Capture the content BEFORE removing it (Section 5), so a delete is
        # reversible by rollback exactly like an overwrite is.
        if keep_version:
            self._keep_prior_version(community_id, server_id, rel_path, target, origin)
        else:
            self._pending_versions.pop(versions, None)
        self._seam.reach(PublishPhase.AFTER_VERSION_CAPTURE)
        # Authoritative edit -> bump the generation, before the
        # mutation.
        self._bump_marker(
            self._server_root(community_id, server_id), API_EDIT_PUBLISHER
        )
        target.unlink()
        _fsync_dir(target.parent)
        # Succeeded: the version it kept records a change that landed.
        self._pending_versions.pop(versions, None)
        self._prune_after_edit(community_id, server_id, rel_path)

    async def delete_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(self._delete_dir, community_id, server_id, rel_path),
        )

    def _delete_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        # No per-file version capture (Port contract): whole-subtree recovery is
        # the backups' job (Section 3.3), and capturing a version per member would
        # be a storage-amplification bomb on a large subtree.
        # Resolve ``current`` and check the precondition INSIDE the server lock:
        # the resolved snapshot dir is a concurrent commit's
        # flip+``_rmtree`` target, so resolving it outside the lock would delete
        # from -- and bump over -- a dead tree. Same lock the commit's re-check
        # takes.
        current = self._current_dir(community_id, server_id)
        target = self._safe_target(current, rel_path)
        # A leaf symlink is never a directory dirent under lstat semantics,
        # matching the listing's ``is_dir=False``: a link to a
        # directory misses here rather than rmtree-ing the subtree it points at.
        # Checked before ``_existing_dir``, which follows the link.
        if _is_symlink(target):
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        # A SOURCE path, so an over-long name is a miss:
        # ``_existing_dir`` answers False rather than raising ENAMETOOLONG.
        if not _existing_dir(target):
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        # Authoritative edit -> bump the generation, before the
        # mutation.
        self._bump_marker(
            self._server_root(community_id, server_id), API_EDIT_PUBLISHER
        )
        # rmtree is per-member unlinks — not crash-atomic.
        shutil.rmtree(target)
        _fsync_dir(target.parent)

    async def rename_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(
                self._rename_file, community_id, server_id, from_path, to_path
            ),
        )

    def _rename_file(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        # No version capture (Port contract): a rename changes
        # only the name, not the content; the caller's content-addressed cache
        # or backups cover recovery.
        # Resolve ``current`` and check the precondition INSIDE the server lock.
        current = self._current_dir(community_id, server_id)
        src = self._safe_target(current, from_path)
        dst = self._safe_target(current, to_path)
        # A leaf symlink SOURCE is refused, never followed: a
        # rename must not move the target the link points at. Checked before
        # ``_existing_file``, which follows the link. (A DESTINATION that names
        # a link is refused a step earlier by the route's never-clobber probe.)
        if _is_symlink(src):
            raise SymlinkRefusedError(f"rel_path {from_path.value!r} is a symlink")
        # ``from_path`` is a SOURCE (over-long -> miss), ``to_path`` a DESTINATION
        # (over-long -> 422, a file-occupied parent -> 409). A
        # directory already at ``to_path`` is in the way too (EISDIR -> 409).
        if not _existing_file(src):
            raise NotFoundError(f"file not found: {from_path.value!r}")
        with _dest_mutation_errnos(to_path):
            dst.parent.mkdir(parents=True, exist_ok=True)
            # A directory at the destination is refused here rather than by the
            # rename's EISDIR, which would come after the bump.
            mode = _dirent_mode(dst)
            if mode is not None and stat.S_ISDIR(mode):
                raise PathOccupiedError(
                    f"rel_path {to_path.value!r} is blocked by an existing entry"
                )
            # Authoritative edit -> bump the generation, before the
            # rename.
            self._bump_marker(
                self._server_root(community_id, server_id), API_EDIT_PUBLISHER
            )
            os.rename(src, dst)
        _fsync_dir(src.parent)
        if dst.parent != src.parent:
            _fsync_dir(dst.parent)

    async def rename_dir(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(
                self._rename_dir, community_id, server_id, from_path, to_path
            ),
        )

    def _rename_dir(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        from_path: RelPath,
        to_path: RelPath,
    ) -> None:
        # No per-file version capture (Port contract): whole-subtree recovery is
        # the backups' job (Section 3.3).
        # Resolve ``current`` and check the precondition INSIDE the server lock.
        current = self._current_dir(community_id, server_id)
        src = self._safe_target(current, from_path)
        dst = self._safe_target(current, to_path)
        # A leaf symlink SOURCE is refused, never followed: a
        # rename must not move the directory the link points at. Checked before
        # ``_existing_dir``, which follows the link. (A DESTINATION that names a
        # link is refused a step earlier by the route's never-clobber probe.)
        if _is_symlink(src):
            raise SymlinkRefusedError(f"rel_path {from_path.value!r} is a symlink")
        # ``from_path`` is a SOURCE (over-long -> miss), ``to_path`` a DESTINATION
        # (over-long -> 422, a file-occupied parent -> 409). Any
        # entry already at ``to_path`` is in the way too (409).
        if not _existing_dir(src):
            raise NotFoundError(f"directory not found: {from_path.value!r}")
        with _dest_mutation_errnos(to_path):
            # Ensure parent directories exist for the destination (e.g. renaming
            # ``a/b`` to ``x/y/z`` needs ``x/y`` to exist).
            dst.parent.mkdir(parents=True, exist_ok=True)
            # An existing destination is refused here, before the bump: rename(2)
            # would replace an empty directory, and fail on a file or a non-empty
            # directory only after the bump.
            if _dirent_mode(dst) is not None:
                raise PathOccupiedError(
                    f"rel_path {to_path.value!r} is blocked by an existing entry"
                )
            # Authoritative edit -> bump the generation, before the
            # rename.
            self._bump_marker(
                self._server_root(community_id, server_id), API_EDIT_PUBLISHER
            )
            os.rename(src, dst)
        _fsync_dir(src.parent)
        if dst.parent != src.parent:
            _fsync_dir(dst.parent)

    async def make_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(self._make_dir, community_id, server_id, rel_path),
        )

    def _make_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        # fs materializes a real empty directory in the live snapshot (it rides the
        # hydrate tar's directory members). A never-snapshotted server has no live
        # snapshot, so _current_dir raises NotFoundError; mkdir requires a working
        # set to exist first (servers seed one at create). Idempotent:
        # an existing directory is fine (make_dir contract).
        # Resolve ``current`` and the target INSIDE the server lock:
        # the resolved snapshot dir is a concurrent commit's
        # flip+``_rmtree`` target, so resolving it outside the lock would mkdir
        # into -- and bump over -- a dead tree. Same lock the commit's re-check
        # takes.
        current = self._current_dir(community_id, server_id)
        target = self._safe_target(current, rel_path)
        # A leaf symlink is refused, never followed: make_dir must
        # not materialize the directory a dangling link points at, nor treat a
        # link-to-a-directory as an idempotent hit. Checked before the mkdir,
        # which follows the link.
        if _is_symlink(target):
            raise SymlinkRefusedError(f"rel_path {rel_path.value!r} is a symlink")
        # A DESTINATION mutation: an over-long name is a 422
        # (NameTooLongError) and a non-directory already at the target/an ancestor
        # is a 409 (PathOccupiedError, EEXIST/ENOTDIR) — matching the never-clobber
        # 409. An existing DIRECTORY stays idempotent (``exist_ok=True``).
        with _dest_mutation_errnos(rel_path):
            # A file at an ancestor or at the name is refused here rather than by
            # the leaf's mkdir, which would come after the bump.
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = _dirent_mode(target)
            if mode is not None and not stat.S_ISDIR(mode):
                raise PathOccupiedError(
                    f"rel_path {rel_path.value!r} is blocked by an existing entry"
                )
            # Authoritative edit -> bump the generation, before the
            # mkdir. An empty directory arguably adds no world
            # content, but bumping uniformly across every authoritative
            # ``current/`` mutation keeps the staleness invariant simple
            # (consistency over a per-op carve-out): the hydrate-skip / clobber
            # reasoning never has to special-case which edit "really" changed the
            # world.
            self._bump_marker(
                self._server_root(community_id, server_id), API_EDIT_PUBLISHER
            )
            target.mkdir(exist_ok=True)
        _fsync_dir(target.parent)

    def _atomic_write(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        target: Path,
        data: bytes | BinaryIO,
    ) -> None:
        """Stage under ``incoming/`` + fsync + atomic rename (Section 4.4).

        The bytes go to ``incoming/write-<id>`` under the server's root, outside
        the working set, so the rename is the only name this puts in ``target``'s
        tree; the caller has already created its parent directories. A listing, an
        export or a backup taken meanwhile sees the target's old content or its new
        one, and never the stage; a hydrate waits for the per-server
        lock the caller holds. The stage is leased before it exists, since the sweep
        removes every unleased entry of ``incoming/``; a stage that a dead process
        left is the sweep's to reclaim. Its name is not built from the target's,
        so a target name of 255 bytes, ``NAME_MAX``, is written as
        on the object backend. A file ``data`` is copied a chunk at a time.
        ``incoming/`` is not fsynced after the rename: a staged name that
        a host crash brings back is a leftover the sweep reclaims.
        """

        stage = self._staging_dir(community_id, server_id, f"write-{uuid.uuid4().hex}")
        self._register_staging(stage)
        try:
            try:
                stage.parent.mkdir(exist_ok=True)
                fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as out:
                    if isinstance(data, bytes):
                        out.write(data)
                    else:
                        shutil.copyfileobj(data, out)
                    out.flush()
                    os.fsync(out.fileno())
                self._seam.reach(PublishPhase.AFTER_FILE_TEMP_WRITE)
                os.replace(stage, target)
                _fsync_dir(target.parent)
            except BaseException:
                stage.unlink(missing_ok=True)
                raise
        finally:
            self._release_staging(stage)

    def _atomic_copy(self, source: Path, target: Path) -> None:
        """temp-sibling + copyfileobj + fsync + atomic rename (Section 5)."""

        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out:
                with source.open("rb") as src:
                    shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
            self._seam.reach(PublishPhase.AFTER_VERSION_TEMP_WRITE)
            os.replace(tmp, target)
            _fsync_dir(target.parent)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _versions_dir(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> Path:
        return self._server_root(community_id, server_id).joinpath(
            "versions", *map(_ring_dir_name, rel_path.parts)
        )

    def _capture_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        source: Path,
        version_id: str,
        origin: VersionOrigin | None,
    ) -> None:
        """Copy the current content of ``source`` into ``versions/`` as
        ``version_id``, then record ``origin`` beside it when one is given
        (Section 5)."""

        versions = self._versions_dir(community_id, server_id, rel_path)
        versions.mkdir(parents=True, exist_ok=True)
        self._atomic_copy(source, versions / version_id)
        if origin is not None:
            _write_version_origin(versions, version_id, origin)

    def _keep_prior_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        source: Path,
        origin: VersionOrigin | None,
    ) -> None:
        """Capture ``source`` as the file's newest version before an edit changes
        it, marked pending from before the copy until that edit succeeds
        (Section 5).

        A pending version that is still the newest, with the file still equal to
        it, was kept by an edit that failed before it changed anything, and
        records no change. It is removed before this capture, so repeating a
        failed edit adds no version to the bounded ring, and the edit that lands
        has its own id, and so date, and origin. Every other version records a
        change that landed, and stays.
        """

        versions = self._versions_dir(community_id, server_id, rel_path)
        pending = self._pending_versions.get(versions)
        if (
            pending is not None
            and self._matches_newest_version(versions, source) == pending
        ):
            self._remove_version(versions, pending)
        # The mark moves on only after the compare and any removal, so a capture
        # that fails at either leaves it to the next one; and before the copy, so
        # a copy that lands but reports a failure is marked.
        version_id = _new_version_id()
        self._pending_versions[versions] = version_id
        self._capture_version(
            community_id, server_id, rel_path, source, version_id, origin
        )

    async def retain_file_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
    ) -> VersionId | None:
        return await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(
                self._retain_file_version, community_id, server_id, rel_path
            ),
        )

    async def record_file_version_origin(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        origin: VersionOrigin,
    ) -> None:
        await self._under_server_lock(
            community_id,
            server_id,
            functools.partial(
                self._record_file_version_origin,
                community_id,
                server_id,
                rel_path,
                version_id,
                origin,
            ),
        )

    def _record_file_version_origin(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        origin: VersionOrigin,
    ) -> None:
        # Only beside a version still in this file's ring, checked under the lock
        # the prune takes, so no sidecar outlives its version (Section 5): one the
        # prune removed (at retention 0, the retain's own) or one this file never
        # held gets none. An over-long name names no version, as at a read.
        versions = self._versions_dir(community_id, server_id, rel_path)
        if _existing_file(versions / version_id.value):
            _write_version_origin(versions, version_id.value, origin)

    def _retain_file_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
    ) -> VersionId | None:
        # Retain the current authoritative bytes as a version unless they already
        # equal the newest retained version: a running edit snapshots
        # the frozen authoritative copy before each edit, and without this dedup
        # repeated edits to one file would push identical copies into the bounded
        # ring and evict distinct at-rest versions.
        #
        # The resolve + stat + hash + copy must run under the per-server lock:
        # without it, a concurrent snapshot commit can flip
        # ``current`` and rmtree the resolved snapshot between resolve and
        # read, yielding a FileNotFoundError → 500 on the edit request.
        try:
            current = self._current_dir(community_id, server_id)
        except NotFoundError:
            return None  # never-published server: nothing authoritative to retain
        target = self._safe_target(current, rel_path)
        # A leaf symlink has no Port-readable content to retain:
        # a no-op, matching the read refusal, checked before ``_existing_file``
        # (which follows the link and would capture the target's bytes).
        if _is_symlink(target):
            return None
        # A SOURCE read of the authoritative copy: an over-long name names
        # nothing to retain, so it is the same no-op as a missing file rather than
        # a raw ENAMETOOLONG, keeping this sibling's over-long answer
        # consistent with the other mutations' 404-for-a-source.
        if not _existing_file(target):
            return None  # no authoritative copy yet: nothing to retain
        versions = self._versions_dir(community_id, server_id, rel_path)
        if self._matches_newest_version(versions, target) is not None:
            return None  # unchanged since the newest retained version: skip churn
        version_id = _new_version_id()
        self._capture_version(
            community_id, server_id, rel_path, target, version_id, None
        )
        self._prune_versions(versions)
        return VersionId(version_id)

    def _matches_newest_version(self, versions: Path, source: Path) -> str | None:
        """The id of the newest retained version under ``versions`` if ``source``
        equals it, else None.

        Compares by size first (a cheap stat reject), then by SHA-256 so two large
        identical blobs are hashed independently rather than both held in memory.
        """

        if not versions.is_dir():
            return None
        names = _ring_members(versions)
        if not names:
            return None
        newest = versions / names[-1]  # ids are time-ordered (_new_version_id)
        if source.stat().st_size != newest.stat().st_size:
            return None
        if _file_sha256(source) != _file_sha256(newest):
            return None
        return names[-1]

    def _prune_versions(self, versions: Path) -> None:
        existing = _ring_members(versions)
        excess = len(existing) - self._version_retention
        for name in existing[:excess] if excess > 0 else []:
            self._remove_version(versions, name)

    def _remove_version(self, versions: Path, name: str) -> None:
        # The origin first, so a fault between the two leaves no sidecar
        # without its version (Section 5). Only a regular file is a sidecar:
        # a directory there is a ring kept under an ``<id>.meta`` name
        # without the leading DEL of :func:`_ring_dir_name`.
        sidecar = versions / (name + VERSION_ORIGIN_SUFFIX)
        if sidecar.is_file():
            sidecar.unlink()
        (versions / name).unlink(missing_ok=True)

    def _prune_after_edit(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> None:
        """Prune the file's version ring once its edit has landed.

        Not inside the capture: an edit that fails before it lands must evict no
        version, since the oldest may be the one a rollback restores, and the
        repeat must still find it. Best-effort, as the post-publish reclaim is:
        the edit is already live, so a fault here is logged rather
        than raised over it, and the ring stays over its size until a later edit
        of the file prunes it.
        """

        versions = self._versions_dir(community_id, server_id, rel_path)
        try:
            self._prune_versions(versions)
        except OSError:
            _LOG.warning(
                "pruning the versions in %s failed; a later edit of the file "
                "prunes them",
                versions,
                exc_info=True,
            )

    async def list_file_versions(
        self, community_id: CommunityId, server_id: ServerId, rel_path: RelPath
    ) -> list[FileVersion]:
        versions = self._versions_dir(community_id, server_id, rel_path)
        # An over-long path names no ring: no versions, not ENAMETOOLONG.
        if not await asyncio.to_thread(_existing_dir, versions):
            return []
        return await asyncio.to_thread(_list_ring, versions)

    async def read_file_version(
        self,
        community_id: CommunityId,
        server_id: ServerId,
        rel_path: RelPath,
        version_id: VersionId,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        versions = self._versions_dir(community_id, server_id, rel_path)
        path = versions / version_id.value
        # An over-long path or version id names no version: a miss, as a read of
        # an over-long name is, not ENAMETOOLONG.
        if not await asyncio.to_thread(_existing_file, path):
            raise NotFoundError(f"version not found: {version_id.value}")
        return await asyncio.to_thread(
            _read_path_whole, path, max_bytes, version_id.value
        )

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


def _as_fs_handle(handle: SnapshotHandle) -> _FsSnapshotHandle:
    if not isinstance(handle, _FsSnapshotHandle):
        raise SnapshotHandleError("handle was not issued by this adapter")
    return handle


def _list_backup_entries(backups: Path) -> list[BackupEntry]:
    """The archives in ``backups/`` with their mtimes, as ``list_backups`` names
    them. An archive deleted after the directory read is not one."""

    if not backups.is_dir():
        return []
    entries: list[BackupEntry] = []
    for path in sorted(backups.iterdir(), key=lambda p: p.name):
        if not path.name.endswith(".tar.gz"):
            continue
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            continue
        entries.append(
            BackupEntry(
                key=BackupKey(path.name[: -len(".tar.gz")]),
                modified_at=dt.datetime.fromtimestamp(mtime, tz=dt.UTC),
            )
        )
    return entries


def _write_kept_backup(server_root: Path, body: bytes) -> None:
    """Replace the server's ``kept-backup.json`` record: a
    temp sibling, fsynced, then an atomic rename, as the generation marker."""

    server_root.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(server_root), prefix=".kept-backup.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, server_root / KEPT_BACKUP_RECORD)
        _fsync_dir(server_root)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _list_stored_servers(communities: Path) -> list[StoredServer]:
    """Every ``communities/<id>/servers/<id>/`` directory, with its kept-backup
    record."""

    if not communities.is_dir():
        return []
    found: list[StoredServer] = []
    for community in sorted(communities.iterdir(), key=lambda p: p.name):
        servers = community / "servers"
        if not servers.is_dir():
            continue
        for server in sorted(servers.iterdir(), key=lambda p: p.name):
            scope = _stored_server_scope(community.name, server.name)
            if scope is None:
                continue
            try:
                raw = (server / KEPT_BACKUP_RECORD).read_bytes()
            except FileNotFoundError:
                kept = None
            else:
                kept = _parse_kept_backup(raw)
            found.append(StoredServer(*scope, kept=kept))
    return found


def _is_stale_spool(path: Path) -> bool:
    """True if a spool temp file is older than the sweep age threshold.

    A spool whose mtime is within ``_SPOOL_SWEEP_MIN_AGE_S`` of now may belong to a
    live write still filling it, so the sweep leaves it alone; an older one is a
    crash leftover and is safe to reclaim. A spool that vanished between the glob and
    the stat is treated as already gone (not stale-to-remove)."""

    try:
        age = time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return False
    return age >= _SPOOL_SWEEP_MIN_AGE_S


def _new_version_id() -> str:
    """A chronologically sortable, collision-resistant version id.

    A zero-padded fixed-width nanosecond timestamp makes lexicographic order equal
    creation order (so :func:`list_file_versions` newest-first and the oldest-first
    pruning in :meth:`_prune_versions` are both correct); a short random suffix
    de-collides ids minted within the same nanosecond. ``uuid1`` would not do:
    its leading ``time_low`` field wraps roughly every 429 s, so its hex is not
    monotonic and sorting could reorder versions across a wrap.
    """

    return f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"


def _ring_dir_name(part: str) -> str:
    """The name path component ``part`` takes below ``versions/``.

    A ring keeps its versions and their origin sidecars as files named ``<id>``
    and ``<id>.meta``, beside the rings of the paths below its file. So a
    component with one of those names takes a leading DEL, which no
    ``RelPath`` component holds: otherwise the ring of ``cfg/<id>`` would be
    the directory where ``cfg``'s version ``<id>`` is a file. Any other
    component keeps its name.
    """

    if is_version_ring_member(part.removesuffix(VERSION_ORIGIN_SUFFIX)):
        return "\x7f" + part
    return part


def _ring_members(versions_dir: Path) -> list[str]:
    """Return sorted names of direct-child files matching the version-id format.

    Excludes child directories (a ring kept under a version-id name without the
    leading DEL of :func:`_ring_dir_name`) and dotfiles (temp files), preventing
    cross-ring pollution.
    """

    return sorted(
        p.name
        for p in versions_dir.iterdir()
        if is_version_ring_member(p.name) and p.is_file()
    )


def _list_ring(versions_dir: Path) -> list[FileVersion]:
    """The ring's versions newest-first, each with its size and origin.

    Ids are time-ordered (:func:`_new_version_id`). Read without the server lock,
    so a member a concurrent prune removes after the directory read is not one.
    """

    found: list[FileVersion] = []
    for name in reversed(_ring_members(versions_dir)):
        try:
            size = (versions_dir / name).stat().st_size
        except FileNotFoundError:
            continue
        found.append(
            FileVersion(
                version_id=VersionId(name),
                size=size,
                origin=_read_version_origin(versions_dir, name),
            )
        )
    return found


def _read_version_origin(versions_dir: Path, name: str) -> VersionOrigin | None:
    """The origin recorded beside version ``name``: none when no file is there,
    or when it does not parse."""

    try:
        raw = (versions_dir / (name + VERSION_ORIGIN_SUFFIX)).read_bytes()
    except OSError as exc:
        if exc.errno in _NOT_A_READABLE_FILE:
            return None
        raise
    return decode_version_origin(raw)


def _write_version_origin(
    versions_dir: Path, version_id: str, origin: VersionOrigin
) -> None:
    """Write the origin sidecar of version ``version_id``: a temp sibling,
    fsynced, then an atomic rename. A crash leaves only the dot-prefixed temp,
    which the sweep reclaims as it does a capture's (Section 5)."""

    fd, tmp_name = tempfile.mkstemp(
        dir=str(versions_dir), prefix=f".{version_id}.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(encode_version_origin(origin))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, versions_dir / (version_id + VERSION_ORIGIN_SUFFIX))
        _fsync_dir(versions_dir)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _file_sha256(path: Path) -> str:
    """SHA-256 of a file, read in bounded chunks (never the whole file in RAM)."""

    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            hasher.update(chunk)
    return hasher.hexdigest()


def _parse_generation_marker(raw: str) -> GenerationStamp:
    """Read the ``generation`` marker's body; both backends share the format.

    An unreadable generation reads as an absent marker. An unreadable base reads
    as none, so it never moves the generation. An empty snapshot line reads as
    none.
    """

    lines = raw.splitlines()
    try:
        generation = int(lines[0]) if lines else 0
    except ValueError:
        return GenerationStamp(0)
    publisher = (lines[1].strip() if len(lines) > 1 else "") or None
    try:
        base = int(lines[2]) if len(lines) > 2 else None
    except ValueError:
        base = None
    snapshot = (lines[3].strip() if len(lines) > 3 else "") or None
    return GenerationStamp(generation, publisher, base, snapshot)


# The record ``DeleteServer`` writes at a server's root naming the backup archive
# it kept there. Both backends share the name and the format.
KEPT_BACKUP_RECORD = "kept-backup.json"


def _format_kept_backup(key: BackupKey | None) -> bytes:
    """The ``kept-backup.json`` body: ``null`` when no archive was kept."""

    kept = None if key is None else key.value
    return json.dumps({"kept_backup": kept}).encode()


def _parse_kept_backup(raw: bytes) -> KeptBackup | None:
    """Read a ``kept-backup.json`` body. One that does not read as a record
    reads as none, never as a record that kept nothing."""

    try:
        body = upstream_json.loads(raw)
    except ValueError:
        return None
    if not isinstance(body, dict) or "kept_backup" not in body:
        return None
    kept = body["kept_backup"]
    if kept is None:
        return KeptBackup(None)
    if isinstance(kept, str) and kept:
        return KeptBackup(BackupKey(kept))
    return None


def _stored_server_scope(
    community: str, server: str
) -> tuple[CommunityId, ServerId] | None:
    """The ids a server's ``communities/<c>/servers/<s>`` names, or ``None`` for
    a name that is not an id."""

    try:
        return CommunityId(uuid.UUID(community)), ServerId(uuid.UUID(server))
    except ValueError:
        return None


def _format_generation_marker(
    generation: int,
    publisher: str | None,
    base: int | None,
    snapshot: str | None = None,
) -> str:
    """The ``generation`` marker's body.

    A base and a snapshot are written only with a publisher. A snapshot without a
    base leaves line 3 empty.
    """

    if publisher is None:
        return str(generation)
    if snapshot is not None:
        return f"{generation}\n{publisher}\n{'' if base is None else base}\n{snapshot}"
    if base is None:
        return f"{generation}\n{publisher}"
    return f"{generation}\n{publisher}\n{base}"


def _dir_has_entries(path: Path) -> bool:
    """True if ``path`` contains at least one entry (the empty-commit gate)."""

    return any(path.iterdir())


def _crosses_a_symlink_parent(literal: str) -> bool:
    """True when a component ABOVE ``literal``'s leaf is a symlink.

    ``literal`` is joined under an already-real base, so its parent chain is clean
    exactly when its realpath is itself — one resolve, no per-component walk. Only
    reached when the full resolve already disagreed with the literal join, so a
    plain path never pays for it; the paths that do are the ones that carry a
    symlink, which only operator SSH can create.

    Splitting leaf from parent is what lets a mutation act on a leaf link as the
    dirent it is and keeps ``path_exists``'s "a link occupies its
    name" intact while the parent chain is not followed.
    """

    parent = os.path.dirname(literal)
    return _realpath(parent) != parent


def _realpath(path: str | Path) -> str:
    """The realpath every resolve of the Section 6 rule takes.

    A non-strict ``os.path.realpath`` swallows every ``OSError`` of a component's
    ``lstat`` and keeps that component literal, so a device fault on a link's
    ``lstat`` would read as "no link": containment and the symlink refusal would
    both pass, and the caller's open would follow the link out of the root. Here
    only a missing component is kept literal, and any other fault is raised.

    A path no open can follow past some component -- below a file, a loop, an
    over-long name (:data:`_NOT_A_LISTABLE_DIR`) -- falls back to the non-strict
    resolve, which keeps that component literal, so the caller's open answers it.
    """

    try:
        return os.path.realpath(path, strict=os.path.ALLOW_MISSING)
    except OSError as exc:
        if exc.errno in _NOT_A_LISTABLE_DIR:
            return os.path.realpath(path)
        raise


def _rmtree(path: Path) -> None:
    """Remove a file/dir/symlink if present; idempotent (no error if absent)."""

    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _remove_tree(path: Path) -> None:
    """:func:`_rmtree`, raising the first fault inside a directory it removes.

    :func:`_rmtree` leaves what it could not remove and says nothing, which a
    caller that must not lose track of a leftover cannot use.
    """

    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        # A fault on the top directory names the argument: a str logs as the path.
        shutil.rmtree(os.fspath(path))


def _log_staging_removal_fault(
    staging: Path, fault: BaseException | bool = True
) -> None:
    _LOG.warning(
        "removing the staging %s failed; the sweep reclaims it under incoming/, "
        "elsewhere it stays until removed",
        staging,
        exc_info=fault,
    )


async def _reclaim_superseded(old_snapshot: Path | None) -> None:
    """Reclaim a publish's superseded snapshot, after the server lock is released.

    The ``_rmtree`` can be gigabytes and must not block edits. Safe
    outside the lock because every edit re-resolves ``current`` UNDER the lock after
    the flip, so once the flip is published no edit can still be writing into the
    old tree. Best-effort: the publish already happened, so a fault
    here is logged and the tree left for the sweep, not raised over it.
    """

    if old_snapshot is None:
        return
    try:
        await asyncio.to_thread(_rmtree, old_snapshot)
    except OSError:
        _LOG.warning(
            "post-publish reclaim of %s failed; the sweep reclaims it",
            old_snapshot,
            exc_info=True,
        )


def _fsync_dir(path: Path) -> None:
    """fsync a directory so a rename/flip within it survives power loss.

    See Section 4.2.
    """

    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _LockHeld(enum.Enum):
    """The answer of a ``_run_if_unlocked`` attempt that found the lock held."""

    LOCK_HELD = enum.auto()


def _thread_fence(fence: ExclusionFence | None) -> Callable[[], None] | None:
    """``fence`` as a call a worker thread holding the server lock can make."""

    if fence is None:
        return None
    return functools.partial(_fence_from_thread, fence, asyncio.get_running_loop())


def _fence_from_thread[T](
    fence: Callable[[], Awaitable[T]], loop: asyncio.AbstractEventLoop
) -> T:
    """Await a caller's fence on ``loop`` from a worker thread.

    The per-server lock is a thread lock held on that worker thread, so the fence
    runs on the event loop while the thread waits for its answer. An error the
    fence raises is raised here, on the thread. Safe because no code acquires
    that lock on the event loop thread.

    The wait is bounded: a fence with no answer after
    ``_FENCE_TIMEOUT_SECONDS`` raises :class:`TimeoutError`, and a loop that has
    stopped raises :class:`RuntimeError`, the fence cancelled either way. The
    caller fails closed, as for a fence that refused, and its thread releases the
    server's lock.
    """

    async def _check() -> T:
        return await fence()

    future = asyncio.run_coroutine_threadsafe(_check(), loop)
    deadline = time.monotonic() + _FENCE_TIMEOUT_SECONDS
    while not concurrent.futures.wait([future], _FENCE_POLL_SECONDS).done:
        if not loop.is_running():
            future.cancel()
            raise RuntimeError("the event loop stopped before the fence answered")
        if time.monotonic() >= deadline:
            future.cancel()
            raise TimeoutError(
                f"the fence did not answer within {_FENCE_TIMEOUT_SECONDS:g} s"
            )
    return future.result()


def _raise_walk_fault(exc: OSError) -> None:
    """``os.walk``'s ``onerror``: raise a listing fault instead of skipping it.

    A directory that vanished (ENOENT) is still skipped. The staging is leased, so
    only a concurrent prune removes it, and the step under the server lock refuses
    that publish by name: the commit's re-check, the restore's fence.
    """

    if exc.errno != errno.ENOENT:
        raise exc


def _staged_properties(staging: Path) -> bytes | None:
    """The bytes of the root ``server.properties`` file a restore staged, or
    ``None`` when the staging holds none. The member rule holds it
    to 4 MiB, and the extraction writes no link."""

    path = staging / "server.properties"
    return path.read_bytes() if path.is_file() else None


def _fsync_tree(root: Path) -> None:
    """fsync every regular file and directory under ``root`` (post-order).

    Mirrors the worker's ``fsyncTree``: child data is made durable before parent
    directory entries, so a power loss after this returns cannot leave torn files
    under a directory whose entry survived. Symlinks are skipped (their target is
    not owned by the tree). A directory the walk cannot list raises, as a failed
    fsync does, rather than being skipped with its entries unsynced;
    one that vanished is a prune (``_raise_walk_fault``).
    """

    for dirpath, _dirnames, filenames in os.walk(
        root, topdown=False, onerror=_raise_walk_fault, followlinks=False
    ):
        for name in filenames:
            filepath = os.path.join(dirpath, name)
            if os.path.islink(filepath):
                continue
            fd = os.open(filepath, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        _fsync_dir(Path(dirpath))


def _tar_stream(
    open_source: Callable[[], Coroutine[Any, Any, tuple[Path, Callable[[], None]]]],
    member_hook: Callable[[Path], None] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> AsyncIterator[bytes]:
    """Stream a tar of the hydrate working set (incremental, error-surfacing).

    ``open_source`` is called on the first iteration: it resolves the live
    snapshot directory and takes the active-reader lease, returning the directory
    and the matching lease-release callback. Deferring it to first iteration
    means a stream that is opened but never consumed never pins a snapshot.

    ``exclude`` names top-level children to skip.

    The tar is generated incrementally in stream mode (``w|``) by a worker thread
    writing into one end of an ``os.pipe``; the generator reads bounded ``_CHUNK``
    blocks from the other end, so peak memory is one pipe buffer plus one chunk —
    never the whole (multi-GB) working set.

    A producer-thread failure is captured and **re-raised to the consumer** after
    the writer is joined, so a partial tar surfaces as an error rather than a
    clean (silently truncated) EOF. The lease is released exactly once, when the
    stream finishes, is closed early, or raises — and not before the writer has
    finished reading the snapshot.
    """

    async def _gen() -> AsyncIterator[bytes]:
        with _translating_io_faults():
            directory, on_close = await open_source()
            # The stream and its writer each hold the lease, and the later to finish
            # releases it: a cancel can stop the stream's wait for the writer while
            # the writer is still reading the snapshot.
            release = _released_by_last(on_close, 2)
            writing = False
            try:
                read_fd, write_fd = os.pipe()
                holder: list[BaseException] = []
                try:
                    writer = threading.Thread(
                        target=_tar_into_fd,
                        args=(
                            directory,
                            write_fd,
                            member_hook,
                            holder,
                            exclude,
                            release,
                        ),
                        daemon=True,
                    )
                    writer.start()
                except BaseException:
                    # No writer owns ``write_fd`` and no read job uses ``read_fd``.
                    os.close(read_fd)
                    os.close(write_fd)
                    raise
                writing = True
                loop = asyncio.get_running_loop()
                reading: asyncio.Future[bytes] | None = None
                try:
                    while True:
                        # Shielded, so a cancel leaves ``reading`` pending until its
                        # thread has finished with ``read_fd``.
                        reading = loop.run_in_executor(None, os.read, read_fd, _CHUNK)
                        chunk = await asyncio.shield(reading)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    # Closing the read end unblocks a writer parked on a full pipe (its
                    # next write raises BrokenPipeError, which the writer swallows), so
                    # join never hangs on early consumer close. A cancel can leave a
                    # read job that has not yet entered ``os.read``; closing under it
                    # would let another open reuse the fd number and the job read that
                    # file instead, so the job's done-callback closes it,
                    # and marks the fault no one is left to observe retrieved.
                    if reading is not None and not reading.done():
                        reading.add_done_callback(
                            functools.partial(
                                _release_after_read,
                                functools.partial(os.close, read_fd),
                            )
                        )
                    else:
                        os.close(read_fd)
                    await asyncio.to_thread(writer.join)
                # The writer finished and we drained to EOF: if it failed mid-tar, the
                # EOF we saw was a truncation, so re-raise its error to the consumer.
                if holder:
                    raise holder[0]
            finally:
                if writing:
                    release()
                else:
                    on_close()

    return _gen()


def _released_by_last(release: Callable[[], None], holders: int) -> Callable[[], None]:
    """A callback each of ``holders`` calls once; the last call runs ``release``."""

    remaining = holders
    lock = threading.Lock()

    def _done() -> None:
        nonlocal remaining
        with lock:
            remaining -= 1
            last = remaining == 0
        if last:
            release()

    return _done


def _tar_into_fd(
    directory: Path,
    write_fd: int,
    member_hook: Callable[[Path], None] | None,
    holder: list[BaseException],
    exclude: frozenset[str],
    release: Callable[[], None],
) -> None:
    """Write a tar of ``directory`` into ``write_fd`` (stream mode), then close it.

    ``exclude`` names top-level children to skip. ``release`` is
    called once the writer is done reading ``directory``.

    Any failure other than the consumer closing early is recorded in ``holder``
    so the consumer can re-raise it instead of mistaking the closed pipe for a
    clean end of stream.
    """

    try:
        with (
            os.fdopen(write_fd, "wb") as out,
            tarfile.open(fileobj=out, mode="w|") as tar,
        ):
            for child in sorted(directory.iterdir(), key=lambda p: p.name):
                if child.name in exclude:
                    continue
                if member_hook is not None:
                    member_hook(child)
                _add_plain(tar, directory, child)
    except BrokenPipeError:
        # The consumer closed early; nothing more to write.
        pass
    except BaseException as exc:  # noqa: BLE001 - surfaced to the consumer below
        holder.append(exc)
    finally:
        release()


# The ``open`` errnos that all mean "no readable file at this path": the path is
# gone (ENOENT -- a delete racing the open, or a dangling symlink), it names a
# directory (EISDIR), it is reached through a non-directory (ENOTDIR), or it is a
# symlink that loops (ELOOP). ELOOP has no dedicated ``OSError`` subclass, so a
# match on exception type would miss it, and the servers-side seam, which
# translates :class:`NotFoundError` only, would report it as a 500.
#
# ENAMETOOLONG is a miss too, not an error: a component longer than the
# filesystem allows cannot name an existing file, so "no such file" is the honest
# answer; ``RelPath`` bounds no component length, so the input arrives from an
# ordinary client ``?path=`` query; and answering a user-supplied bad path with a
# 500 misattributes a client error to the server.
#
# It stays a filter rather than a bare ``except OSError``: EACCES and EIO name a
# path that does exist, and reporting them as a missing file would hide a real
# failure behind a 404.
_NOT_A_READABLE_FILE = frozenset(
    {errno.ENOENT, errno.EISDIR, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG}
)

# The same set for a directory LISTING, derived rather than restated so the two can
# never drift: ``opendir`` has no EISDIR case (a directory is what it wants), and
# every remaining errno means the same "nothing listable here" -- including ENOTDIR,
# which is how a path naming a plain file reports, a miss like a vanished
# directory.
_NOT_A_LISTABLE_DIR = _NOT_A_READABLE_FILE - {errno.EISDIR}


def _is_symlink(path: Path) -> bool:
    """``Path.is_symlink`` where a name the fs cannot hold is absent, not a raise.

    Sibling of :func:`_existing_file`. The leaf-symlink check
    every mutation runs before its over-long handling must not itself raise
    ENAMETOOLONG on a name past ``NAME_MAX``: such a name holds nothing, a symlink
    included, so it is simply not a link and the mutation's existing over-long path
    still decides it (a miss for a source, :class:`NameTooLongError` for a
    destination). ``lstat`` never follows the leaf, and an intermediate symlink is
    already refused by :meth:`FsStorage._safe_target`, so ENAMETOOLONG is the only
    fold that matters here; every other ``OSError`` (EACCES / EIO) still propagates.
    """

    try:
        return path.is_symlink()
    except OSError as exc:
        if exc.errno in _NOT_A_READABLE_FILE:
            return False
        raise


def _existing_file(path: Path) -> bool:
    """``Path.is_file`` where a name the fs cannot hold is absent, not a raise.

    A mutation's SOURCE precheck (delete, rename-from). ``is_file`` already answers
    False for a gone / non-directory-reached / looping path, but pathlib RE-RAISES
    ENAMETOOLONG, which would make an over-long source a 500 where a read answers
    a clean miss. Folding the same ``_NOT_A_READABLE_FILE`` set here makes the
    source precheck agree with the reads: a name that long can hold nothing, so it is
    absent. Every other ``OSError`` (EACCES / EIO — a path that DOES exist) still
    propagates, exactly as it does on the read side.
    """

    try:
        return path.is_file()
    except OSError as exc:
        if exc.errno in _NOT_A_READABLE_FILE:
            return False
        raise


def _existing_dir(path: Path) -> bool:
    """``Path.is_dir`` sibling of :func:`_existing_file` for a directory source."""

    try:
        return path.is_dir()
    except OSError as exc:
        if exc.errno in _NOT_A_READABLE_FILE:
            return False
        raise


def _dirent_mode(path: Path) -> int | None:
    """The ``lstat`` mode of ``path``, or ``None`` when nothing is there.

    How a destination mutation refuses what its own syscall would refuse, before
    it bumps the generation. ENAMETOOLONG propagates, for the caller's
    :func:`_dest_mutation_errnos` to translate.
    """

    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None


@contextlib.contextmanager
def _dest_mutation_errnos(rel_path: RelPath) -> Iterator[None]:
    """Translate a DESTINATION mutation's raw fs errnos into storage outcomes.

    A mutation creating or descending to ``rel_path`` (write, make_dir, a rename
    destination) can raise, on an ordinary client request that ``RelPath`` did not
    bound:

    - ENAMETOOLONG — the name the caller GAVE is past the fs ``NAME_MAX``. Unlike a
      read's over-long name (a miss), a destination the mutation cannot create
      is a client error: :class:`NameTooLongError` (the seam maps it to 422).
    - EEXIST / ENOTDIR — a regular file already sits at the target, or an ancestor is
      a file the path has to descend through. Something is in the way, so it is the
      never-clobber's conflict: :class:`PathOccupiedError` (the seam maps it to 409).
    - EISDIR — a file rename whose target is a directory. The same
      conflict, the directory being what is in the way.

    Every other ``OSError`` propagates unchanged (EACCES / EIO name a real failure,
    not a client-supplied bad name), mirroring the read-side filter's discipline.
    """

    try:
        yield
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            raise NameTooLongError(
                f"rel_path {rel_path.value!r} names an over-long destination"
            ) from exc
        if exc.errno in (errno.EEXIST, errno.ENOTDIR, errno.EISDIR):
            raise PathOccupiedError(
                f"rel_path {rel_path.value!r} is blocked by an existing entry"
            ) from exc
        raise


def _open_readable_sync(path: Path, not_found: str) -> io.BufferedReader:
    """Open ``path`` for reading, reporting "names no readable file" as a miss.

    The single translation point shared by every fs read of one file -- the three
    stream helpers, ``_read_file`` and ``backup_size``: for each of them the open
    IS the existence check, so every failure meaning the path names no readable
    file has to arrive as the Port's own :class:`NotFoundError` (message
    ``not_found``). Every other ``OSError`` propagates unchanged.
    """

    try:
        return open(path, "rb")
    except OSError as exc:
        if exc.errno in _NOT_A_READABLE_FILE:
            raise NotFoundError(not_found) from exc
        raise


async def _open_readable(path: Path, not_found: str) -> io.BufferedReader:
    """:func:`_open_readable_sync` off the event loop, for the async stream helpers.

    A cancelled caller's handle is closed once the open finishes.
    """

    return await _acquire_off_loop(
        _close_orphaned_handle, _open_readable_sync, path, not_found
    )


# A directory the subtree measure opens: never through a link, and not handed to
# a child process.
_WALK_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _measure_subtree(target: Path, not_found: str, max_depth: int) -> SubtreeExtent:
    """Measure ``target``'s subtree on its names' bytes, each path
    as an object key would hold it (``member_name.key_bytes``).

    Each directory is opened by its name relative to its parent's descriptor, as
    the Worker's snapshot walk opens them, so no path the walk hands the kernel
    is longer than one name: a subtree whose absolute paths pass ``PATH_MAX`` is
    measured like any other. The walk holds one descriptor per level it is in,
    and opens no directory ``max_depth`` levels below or deeper, so it holds at
    most ``max_depth`` of them, as the Worker's walk stops at its depth bound:
    a directory at that level is counted, and nothing below it is. It never
    follows a link: a symlink is a name, as the listing describes it.
    A directory that vanishes, or stops being one, between its listing and its
    open is left out below its own name, as a listing leaves out a child that
    vanishes. ``target`` itself not being a directory is the listing's miss; any
    other failure surfaces as the ``OSError`` it is.
    """

    try:
        top = os.open(target, _WALK_DIR_FLAGS)
    except OSError as exc:
        if exc.errno in _NOT_A_LISTABLE_DIR:
            raise NotFoundError(not_found) from exc
        raise
    depth = longest = 0
    # One frame per level the walk is in: the directory's descriptor, its path
    # below ``target``, its level and the subdirectories it has left to walk.
    frames: list[tuple[int, bytes, int, list[bytes]]] = []

    def enter(fd: int, below: bytes, level: int) -> None:
        nonlocal depth, longest
        subdirectories: list[bytes] = []
        # Framed before the listing, so a failing listing still closes it.
        frames.append((fd, below, level, subdirectories))
        with os.scandir(fd) as entries:
            for entry in entries:
                name = os.fsencode(entry.name)
                path = below + b"/" + name if below else name
                longest = max(longest, key_bytes(os.fsdecode(path)))
                if entry.is_dir(follow_symlinks=False):
                    depth = max(depth, level + 1)
                    if level + 1 < max_depth:
                        subdirectories.append(name)

    try:
        enter(top, b"", 0)
        while frames:
            fd, below, level, subdirectories = frames[-1]
            if not subdirectories:
                frames.pop()
                os.close(fd)
                continue
            name = subdirectories.pop()
            try:
                child = os.open(name, _WALK_DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                # Gone, or no longer a directory: a file, or a symlink, which
                # ``O_DIRECTORY`` with ``O_NOFOLLOW`` refuses as ENOTDIR too.
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    continue
                raise
            enter(child, below + b"/" + name if below else name, level + 1)
    finally:
        for fd, *_ in frames:
            os.close(fd)
    return SubtreeExtent(depth=depth, longest=longest)


def _list_children(target: Path, not_found: str) -> list[Path]:
    """List ``target``'s children sorted by name, reporting a miss as ``NotFoundError``.

    The listing IS the existence check, for the reason the open is one in
    :func:`_open_readable_sync`: the reader lease pins the snapshot
    directory, not the subtrees inside it, so a ``delete_dir`` could land between
    an ``is_dir()`` pre-check and this ``iterdir`` and make it raise a bare
    ``FileNotFoundError``, which the servers seam does not translate.
    """

    try:
        return sorted(target.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        if exc.errno in _NOT_A_LISTABLE_DIR:
            raise NotFoundError(not_found) from exc
        raise


def _list_entries(target: Path, not_found: str) -> list[DirEntry]:
    """Describe one directory level: the shared body of both fs listings.

    ``_list_children`` covers the window on the listing TARGET; this covers the
    one on each listed CHILD. ``iterdir`` drains an ``os.scandir`` into
    a list before it yields anything, so what it returns is an atomic snapshot of
    the directory, and every name in it is then described by a separate ``stat``.
    A child unlinked in between makes that stat raise a bare
    ``FileNotFoundError``, which the servers seam does not translate, so one
    delete anywhere in the directory would fail the whole listing.

    Such an entry is OMITTED: the listing then describes the directory as of a
    moment just after the snapshot, which is both what a user expects (the file is
    gone, so it is not listed) and what the object backend already does -- its
    listing is one ``list_objects`` response, which a concurrently deleted key
    simply is not in, and which never fails per entry.

    ENOENT alone, and one ``stat`` rather than ``is_dir()`` + ``stat()`` so the
    entry is described from a single observation. Every other errno means
    something other than "this entry is gone" and still surfaces: EACCES/EIO name
    a child that exists, and ENOTDIR means the PARENT stopped being a directory
    under the listing -- silently dropping entries for those would hide a real
    failure behind a short listing.

    The describing call is an ``lstat``: an entry is described as what the
    DIRENT is, never as what it points at. A target-following
    ``stat`` cannot describe two children that have not vanished at all — a
    dangling symlink raises ENOENT, which the rule above would swallow, and a
    symlink loop raises ELOOP, which would fail the whole listing. Both are real
    dirents ``ls`` shows; ``lstat`` succeeds on both, so they need no special
    case. It also makes an unbounded walk of a cyclic directory symlink
    structurally impossible. The cost is that a symlink to a DIRECTORY is
    reported as a file carrying the link's own size (the target string's length)
    rather than as a navigable directory. That is accepted: the Worker's
    running-server listing does not follow the link either (``unix.Fstatat`` with
    ``AT_SYMLINK_NOFOLLOW``), and gives the link's own size too.
    """

    children = _list_children(target, not_found)
    entries = []
    for child in children:
        try:
            info = child.lstat()
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                continue
            raise
        is_dir = stat.S_ISDIR(info.st_mode)
        entries.append(
            DirEntry(
                name=child.name,
                is_dir=is_dir,
                size=0 if is_dir else info.st_size,
            )
        )
    # Every entry vanishing is how a ``delete_dir`` of this very directory looks
    # from here, and answering ``[]`` would report a directory that is GONE as one
    # that exists and is empty, contradicting the listing's miss for a missing
    # directory. Confirming the directory afterwards is not a pre-check: it acts
    # on the LATER observation, and only in the one case the omission above
    # created (a genuinely empty directory has no children to omit and never
    # reaches it).
    if children and not entries and not target.is_dir():
        raise NotFoundError(not_found)
    return entries


def _read_whole(handle: io.BufferedReader, max_bytes: int | None, name: str) -> bytes:
    """An opened file's bytes, or past ``max_bytes`` a refusal with none read.

    The size judged is ``fstat`` on the handle, the file that was opened, as
    :func:`_size_of_readable` sizes one.
    """

    if max_bytes is not None and os.fstat(handle.fileno()).st_size > max_bytes:
        raise FileTooLargeToReadError(f"{name!r} is over {max_bytes} bytes")
    return handle.read()


def _read_path_whole(path: Path, max_bytes: int | None, name: str) -> bytes:
    """:func:`_read_whole` of the file at ``path``."""

    with open(path, "rb") as handle:
        return _read_whole(handle, max_bytes, name)


def _size_of_readable(path: Path, not_found: str) -> int:
    """Size of a stored file, with the open as the existence check.

    ``fstat`` on the handle rather than ``stat`` on the path, so the size reported
    is the file that was actually opened and the miss is the same
    :class:`NotFoundError` :func:`_open_readable_sync` raises everywhere else --
    including for a path that names a directory, which a bare ``stat`` would
    happily size.
    """

    with _open_readable_sync(path, not_found) as handle:
        return os.fstat(handle.fileno()).st_size


class _OffLoopReader:
    """A file read by executor jobs, then closed.

    A cancel during a job's await does not stop the job's thread, which holds the
    buffered reader's lock while it reads or seeks. Closing the file then waits for
    that lock, so the cancel would wait for the job too. So each job is awaited
    shielded, and a caller cancelled during one returns at once: the job's
    completion closes the file instead, and :meth:`close` leaves it to that job.
    ``closing`` is what the close closes: the handle, or a
    :class:`_ClosedThenReleased` that releases what it holds once the handle is
    closed.
    """

    def __init__(self, closing: _Closable) -> None:
        self._closing = closing
        self._abandoned = False

    async def run(self, fn: Callable[..., _R], *args: Any) -> _R:
        job = asyncio.get_running_loop().run_in_executor(None, fn, *args)
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            # The cancelled caller no longer observes the job's fault, so it is
            # marked retrieved before the close.
            job.add_done_callback(
                functools.partial(
                    _release_after_read,
                    functools.partial(_close_abandoned, self._closing),
                )
            )
            self._abandoned = True
            raise

    async def close(self) -> None:
        """Close the file and wait for it, unless a cancelled job closes it."""

        if not self._abandoned:
            await _close_off_loop(self._closing)


def _file_stream(
    path: Path, byte_range: tuple[int, int] | None = None, *, not_found: str
) -> AsyncIterator[bytes]:
    """Yield a stored file's bytes in chunks (JAR / backup egress).

    The open IS the existence check: a caller-side ``is_file()``
    pre-check plus this lazy open would leave a window in which a concurrent
    delete made the stream raise a bare ``FileNotFoundError``, which the
    servers-side adapter seams do not translate (they translate
    :class:`NotFoundError` only). Opening once and reporting the miss as
    ``NotFoundError`` (message ``not_found``) leaves no window. The open stays on the
    first iteration, so a stream that is opened but never consumed holds no
    descriptor.

    ``byte_range`` is an inclusive ``(first, last)`` pair: the handle seeks to
    ``first`` and yields exactly ``last - first + 1`` bytes, so serving the tail
    of a multi-GB archive never reads the head.

    A caller cancelled during a seek or read returns at once, and the job's
    completion closes the handle.
    """

    async def _gen() -> AsyncIterator[bytes]:
        with _translating_io_faults():
            handle = await _open_readable(path, not_found)
            reader = _OffLoopReader(handle)
            try:
                remaining = None
                if byte_range is not None:
                    first, last = byte_range
                    await reader.run(handle.seek, first)
                    remaining = last - first + 1
                while remaining is None or remaining > 0:
                    want = _CHUNK if remaining is None else min(_CHUNK, remaining)
                    chunk = await reader.run(handle.read, want)
                    if not chunk:
                        return
                    if remaining is not None:
                        remaining -= len(chunk)
                    yield chunk
            finally:
                await reader.close()

    return _gen()


def _leased_file_stream(
    open_source: Callable[[], Awaitable[tuple[io.BufferedReader, Callable[[], None]]]],
) -> AsyncIterator[bytes]:
    """Stream one file's bytes in chunks under an active-reader lease.

    ``open_source`` is awaited on the first iteration: it takes the active-reader
    lease, opens the target file, and returns the handle plus the matching
    lease-release callback. Deferring it to first iteration means a stream opened
    but never consumed never pins a snapshot (mirroring :func:`_tar_stream`). The
    lease is released exactly once, once the handle's close has finished: when the
    stream finishes, is closed early, or raises. A caller cancelled during the
    close leaves the close running, and the lease with it. A caller
    cancelled during a read returns at once, and the read's completion closes the
    handle and then releases the lease.

    The open IS the existence check, as in :func:`_file_stream`: the lease
    protects the snapshot DIRECTORY, not the files in it, so a ``delete_file``
    unlinking in place could land between a pre-check and this open and make the
    stream raise a bare ``FileNotFoundError``, which the servers-side seam does
    not translate (it translates :class:`NotFoundError` only). Opening through
    :func:`_open_readable_sync`, which reports every "names no readable file" errno
    as ``NotFoundError``, removes the window. The open stays on the first
    iteration, so a stream that is opened but never consumed holds no descriptor.
    """

    async def _gen() -> AsyncIterator[bytes]:
        with _translating_io_faults():
            handle, on_close = await open_source()
            reader = _OffLoopReader(_ClosedThenReleased(handle, on_close))
            try:
                while True:
                    chunk = await reader.run(handle.read, _CHUNK)
                    if not chunk:
                        return
                    yield chunk
            finally:
                await reader.close()

    return _gen()


class _ClosedThenReleased:
    """``handle``, whose close releases what it holds once done.

    A reader's lease, or a spool's count as staging work. The release runs on the
    closing thread, so a close its cancelled caller left running still holds it
    until it finishes.
    """

    def __init__(
        self, handle: io.BufferedReader | io.BufferedWriter, release: Callable[[], None]
    ) -> None:
        self._handle = handle
        self._release = release
        self.name = getattr(handle, "name", handle)

    def close(self) -> None:
        try:
            self._handle.close()
        finally:
            self._release()


def _plain_member_filter(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo:
    """The extraction filter of both ingest paths: ``data``, minus link members.

    ``tarfile.data_filter`` (Python 3.12+) refuses absolute paths, ``..`` escapes,
    devices and other unsafe members — the tar-side traversal defence — but admits
    a hard link or symlink that stays inside ``dest``. The store holds plain files
    and directories only: the Worker's hydrate refuses a link member
    outright, so a link taken in here would come back out in an archive no Worker
    can unpack, on every hydrate of the server. A link member is refused the way
    ``data`` refuses its unsafe ones, with a :class:`tarfile.FilterError`, and so
    is a non-canonical name (:func:`is_canonical_name`), which
    ``data`` would accept.
    """

    if not is_canonical_name(member.name, is_dir=member.isdir()):
        raise tarfile.FilterError(f"{member.name!r} is not a canonical name")
    safe = tarfile.data_filter(member, dest)
    if not (safe.isfile() or safe.isdir()):
        raise tarfile.FilterError(f"{member.name!r} is a link")
    return safe


def _extract_tar_into(spool: Path, dest: Path) -> None:
    """Extract the plain tar at ``spool`` into ``dest``, sandboxed.

    The spool is read forward, one member at a time, so the whole archive is
    never held in memory at once. A snapshot is a plain tar, so a compressed one
    does not read as a tar at all. :func:`_plain_member_filter`
    judges each member as the walk reaches it, before that member is extracted,
    and refuses an unsafe or link member, so no link is looked up by name.

    The walk must end at the end-of-archive marker, with only zeros after it, or
    the extraction raises ``ReadError``: ``tarfile`` takes a header
    it cannot read, past the first, for the end of the archive, which would
    publish the members before it alone. :class:`EndCheckedReader` tells where
    the walk stopped only in ``r:``, since in ``r|`` ``tarfile`` reads whole
    records. The spool is a file, so ``r:`` can read it. Extracting every member
    in order seeks back only when a member's data runs past the member, a GNU
    sparse map that takes more than the member stores, and the reader refuses
    that seek as ``ReadError`` too.

    The spool is read through restore's reader stack, the
    decompressor aside: :class:`CappedReader` beneath :class:`EndCheckedReader`,
    held to the storage walks' header limits (``STORAGE_HEADER_LIMITS``). Going
    past one, or a chain of extended headers too long for ``tarfile`` to read, is
    ``ReadError``. The cap is the spool's own length: the data plane bounds the
    body the spool holds, so the count refuses nothing more.

    The walk keeps no member it has passed: ``tarfile`` is opened
    not to keep the members it reads (``stream=True``), and each member is
    extracted as the walk reaches it, as restore extracts one. A directory's
    modification time is the one its last entry left, as after a restore.

    A member whose name this filesystem cannot hold under ``dest``
    (ENAMETOOLONG) is refused as a ``FilterError`` too, not a raw
    ``OSError``: the filter holds a member to the member-name rule's 847 bytes
    first, but the staging directory's own path comes before a
    member's, under a storage root of any length. So is a member at a path an
    earlier member named as the other kind, a file where a directory goes or a
    directory where a file goes (:func:`_named_both_ways_refused`), which the
    Worker's pack never writes.
    """

    with (
        open(spool, "rb") as fileobj,
        tarfile.TarFile(
            fileobj=(
                stream := EndCheckedReader(
                    CappedReader(fileobj, os.fstat(fileobj.fileno()).st_size),
                    header_limits=STORAGE_HEADER_LIMITS,
                )
            ),
            mode="r",
            tarinfo=HeaderCheckedTarInfo,
            stream=True,
        ) as tar,
    ):
        for member in stream.members(tar):
            with (
                _name_too_long_refused(member.name),
                _named_both_ways_refused(member.name),
            ):
                tar.extract(member, dest, filter=_ingest_member_filter)
        for _zeros in stream.read_past_end_marker():
            pass


@contextlib.contextmanager
def _name_too_long_refused(name: str) -> Iterator[None]:
    """Refuse the member ``name`` as a ``FilterError`` if the filesystem cannot
    hold its name.

    A component past ``NAME_MAX``, or a path past ``PATH_MAX`` once joined to the
    directory it is extracted into, raises ``ENAMETOOLONG``, from the filter's
    path resolution or from the extraction, whichever reaches the name first.
    Refused, it is a member the ingest refuses and an archive nothing can be
    restored from, rather than a raw ``OSError``. Restore and the ingest refuse
    a member the member-name rule refuses before it gets here, so
    only a path joined to a storage root longer than STORAGE.md Section 6.2
    allows still reaches ``PATH_MAX``.
    """

    try:
        yield
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        raise tarfile.FilterError(
            f"{name!r} has a name too long for this filesystem"
        ) from exc


# What extracting a member into a restore's or a snapshot ingest's staging raises
# when an earlier member named its path, or a directory above it, as the other
# kind: a file where its directory goes (EEXIST, ENOTDIR),
# or a directory where it goes as a file (EISDIR). The staging holds nothing but
# the archive's own members, and the ingest's spool.
_NAMED_BOTH_WAYS_ERRNOS = frozenset({errno.EEXIST, errno.ENOTDIR, errno.EISDIR})


@contextlib.contextmanager
def _named_both_ways_refused(name: str) -> Iterator[None]:
    """Refuse the member ``name`` as a ``FilterError`` if the archive names its
    path both as a file and as a directory.

    The filesystem holds the restore's or the ingest's members as it extracts
    them, so the member that collides with an earlier one fails there, as an
    ``OSError`` of :data:`_NAMED_BOTH_WAYS_ERRNOS`. Refused, it is an archive
    nothing can be restored or published from, as on object
    (``archive_member.MemberPaths``), rather than a raw ``OSError`` that names the
    staging directory.
    """

    try:
        yield
    except OSError as exc:
        if exc.errno not in _NAMED_BOTH_WAYS_ERRNOS:
            raise
        raise tarfile.FilterError(
            f"{name!r}, or a directory above it, is named both as a file and as "
            "a directory"
        ) from exc


def _ingest_member_filter(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """:func:`_plain_member_filter` on the member read without the tar root
    prefix; the ``./`` root entry itself is skipped.

    A member at an absolute or ``..`` name (:func:`traversal_reason`) is refused
    first, as the object ingest refuses one: ``data`` would take a ``..`` that
    stays inside ``dest`` and extract the member under another name. So is a
    member the member-name rule refuses (:func:`member_name_reason`), as the
    Worker packs none: past its
    depth, ``tarfile`` creates a member's missing parents with the recursive
    ``os.makedirs``, which raises ``RecursionError`` about 1,000 levels down.
    """

    plain = without_tar_root_prefix(member)
    if plain is None:
        return None
    if (reason := traversal_reason(plain) or member_name_reason(plain)) is not None:
        raise tarfile.FilterError(f"{plain.name!r} {reason}")
    return _plain_member_filter(plain, dest)


def _add_plain(
    tar: tarfile.TarFile,
    directory: Path,
    child: Path,
    on_member: Callable[[str], None] | None = None,
) -> None:
    """Add ``child`` of ``directory`` to ``tar`` as plain files and directories.

    The emit-side half of :func:`_plain_member_filter`, for a store
    that holds a link all the same — one written before the ingest refusal, or out
    of band. ``tarfile`` writes the second name of a hard-linked file as a link
    member; it goes out as a regular file with the file's bytes instead. A symlink
    or special file is left out, as the Worker's own pack leaves it out.

    The tree is walked with an explicit stack, each entry added with
    ``recursive=False``: ``tarfile.add``'s own walk recurses once a directory
    level, so a tree about 1,000 levels deep would raise ``RecursionError``. The
    walk adds what that recursion would add, in its order: a directory
    before its entries, those sorted by name, entering each directory the filter
    keeps.

    ``on_member`` is called with each entry's name before the entry is read.
    """

    # Whether the filter kept the entry just added as a directory, to enter.
    entered = False

    def _plain(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        nonlocal entered
        if info.islnk():
            info.type = tarfile.REGTYPE
            info.linkname = ""
            info.size = os.lstat(directory / info.name).st_size
        entered = info.isdir()
        return info if info.isfile() or info.isdir() else None

    pending = [child.name]
    while pending:
        arcname = pending.pop()
        if on_member is not None:
            on_member(arcname)
        tar.add(directory / arcname, arcname=arcname, recursive=False, filter=_plain)
        if entered:
            entered = False
            names = sorted(os.listdir(directory / arcname), reverse=True)
            pending.extend(f"{arcname}/{name}" for name in names)


def _write_tar_gz(
    directory: Path,
    archive: Path,
    max_bytes: int | None = None,
    max_entries: int | None = None,
    on_member: Callable[[str], None] | None = None,
) -> None:
    """Write a self-contained gzip-compressed tar of ``directory`` to ``archive``.

    With ``max_bytes``, a tar longer than that is :class:`ArchiveTooLargeError`,
    and with ``max_entries``, one of more members than that (:class:`_CappedTarGz`).
    ``on_member`` is called with each member's name before the member is read.
    """

    with _CappedTarGz(archive, max_bytes, max_entries) as tar:
        for child in sorted(directory.iterdir(), key=lambda p: p.name):
            _add_plain(tar, directory, child, on_member)


class _CappedTarGz:
    """A tar written gzip-compressed to ``path``, at most ``max_bytes`` long
    and of at most ``max_entries`` members.

    Restore and the health check count every byte of a backup's tar toward
    their decompressed-size cap, and so does the upload gate toward the same
    figure, so a backup whose tar is longer could be neither restored nor
    uploaded again. Each byte :attr:`tar` writes is counted as it is handed to
    gzip, headers, padding and the end-of-archive marker included, and the write
    that would take the tar past ``max_bytes`` is :class:`ArchiveTooLargeError`
    instead. The upload gate counts the members it walks toward its entry cap,
    so :attr:`tar` counts the members it adds, and the one past ``max_entries``
    is :class:`ArchiveTooLargeError` too. ``None`` writes without that cap.

    Use it as ``with _CappedTarGz(path, max_bytes) as tar``, or close
    :attr:`tar`, which writes the end-of-archive marker, and then call
    :meth:`close`. ``tarfile`` leaves a file object it was handed open, so this
    closes it.
    """

    def __init__(
        self, path: Path, max_bytes: int | None, max_entries: int | None = None
    ) -> None:
        self._gz = gzip.GzipFile(path, "wb")
        try:
            self.tar = _CountedMembers.open(
                fileobj=_CountedWrites(self._gz, max_bytes), mode="w"
            )
            self.tar.max_entries = max_entries
        except BaseException:
            self._gz.close()
            raise

    def close(self) -> None:
        """Close the gzip stream.

        Without :attr:`tar` closed first, as after a failure, the end-of-archive
        marker is left out of a spool the caller removes, as ``TarFile`` leaves it
        out. Written there, it could pass the cap and replace the failure.
        """

        self._gz.close()

    def __enter__(self) -> tarfile.TarFile:
        return self.tar

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None:
                self.tar.close()
        finally:
            self.close()


class _CountedMembers(tarfile.TarFile):
    """A ``TarFile`` that counts the members it adds.

    The one past :attr:`max_entries` is :class:`ArchiveTooLargeError`, refused
    before it is written. ``None`` counts without a cap.

    A member whose data arrives a piece at a time is written as :meth:`addfile`
    writes it, without the data held whole: :meth:`addheader`, its
    ``size`` bytes of data written to :attr:`fileobj`, then :meth:`addpadding`.
    """

    max_entries: int | None = None
    _added = 0

    def addfile(
        self, tarinfo: tarfile.TarInfo, fileobj: SupportsRead[bytes] | None = None
    ) -> None:
        self._count()
        super().addfile(tarinfo, fileobj)

    def addheader(self, tarinfo: tarfile.TarInfo) -> None:
        """Count ``tarinfo`` and write its header, as :meth:`addfile` does first."""

        self._count()
        header = tarinfo.tobuf(self.format, self.encoding, self.errors)
        self.fileobj.write(header)
        self.offset += len(header)

    def addpadding(self, tarinfo: tarfile.TarInfo) -> None:
        """Pad ``tarinfo``'s data to a whole block, as :meth:`addfile` does last."""

        blocks, remainder = divmod(tarinfo.size, tarfile.BLOCKSIZE)
        if remainder:
            self.fileobj.write(tarfile.NUL * (tarfile.BLOCKSIZE - remainder))
            blocks += 1
        self.offset += blocks * tarfile.BLOCKSIZE

    def _count(self) -> None:
        if self.max_entries is not None and self._added >= self.max_entries:
            raise ArchiveTooLargeError(
                f"backup archive exceeds {self.max_entries} members"
            )
        self._added += 1


class _CountedWrites(io.RawIOBase):
    """``stream``'s writes, counted: past ``max_bytes`` is ArchiveTooLargeError.

    The one that would go past it is refused before it is written. ``None``
    counts without a cap. :meth:`tell` is the count, where ``tarfile`` starts.
    """

    def __init__(self, stream: io.BufferedIOBase, max_bytes: int | None) -> None:
        super().__init__()
        self._stream = stream
        self._max_bytes = max_bytes
        self._written = 0

    def writable(self) -> bool:
        return True

    def write(self, data: Buffer, /) -> int:
        size = memoryview(data).nbytes
        if self._max_bytes is not None and self._written + size > self._max_bytes:
            raise ArchiveTooLargeError(
                f"backup archive exceeds {self._max_bytes} decompressed bytes"
            )
        self._written += size
        return self._stream.write(data)

    def tell(self) -> int:
        return self._written


def _warn_dropped_reserved_members(dropped: int, key: BackupKey) -> None:
    """Say how many reserved root members a restore left out."""

    if dropped:
        _LOG.warning(
            "restore of backup %s dropped %d archive member(s) at the reserved "
            "generation-marker name .mcsd_generation*",
            key.value,
            dropped,
        )


def _extract_tar_gz_into(archive: Path, dest: Path, max_bytes: int) -> int:
    """Extract a restore ``tar.gz`` into ``dest``, traversal-safe and size-bounded.

    :func:`refuse_unrestorable_member` judges each member first, by the rule the
    object backend shares: a link, special, absolute or ``..``
    member is :class:`ArchiveUnreadableError`. :func:`_plain_member_filter` then
    applies ``data_filter``'s remaining protections. On top of both, the
    DECOMPRESSED bytes are bounded by ``max_bytes``: a gzip member can expand
    ~1000x past the compressed body, so the size cap aborts a bomb
    (:class:`ArchiveTooLargeError`) before it fills the disk. The count is
    over actual bytes read, not the forgeable member header. Every byte
    decompressed counts, as at the upload gate: the stream is read
    through ``CappedReader``, so headers, extended-header data, skipped data,
    padding and the read past the end-of-archive marker count as member data
    does. What each file member holds counts toward the same cap on its own, as
    it is drained: for a sparse member that includes holes restore writes but
    nothing decompresses.

    The walk is held to the storage walks' header limits
    (``STORAGE_HEADER_LIMITS``): at most 1 MiB of headers between two members,
    32 PAX records a member, 8 Mi characters of names, link names and PAX
    records plus 16 Ki a member, and 1,000,000 GNU sparse regions in all. Going
    past one, or a chain of extended headers too long for
    ``tarfile`` to read, is :class:`ArchiveUnreadableError`.

    ``tarfile`` is opened not to keep the members it reads (``stream=True``),
    so the walk holds one member at a time, however many.

    An archive whose bytes cannot be read back — truncated, or damaged gzip / tar
    framing — raises :class:`ArchiveUnreadableError`. So does one
    holding a member the filter refuses: it reads, but nothing can
    be restored from it, override or not, which is the verdict that error models.
    So does one holding a member whose name this filesystem cannot hold
    (ENAMETOOLONG), which the object backend restores. So does one
    that names one path both as a file and as a directory, as on
    object: here the extraction of the later member fails
    (:func:`_named_both_ways_refused`), so the walk keeps no member's path.

    The archive is read to its end, as the upload gate reads it: the
    tar is decompressed by ``GzipReader`` and walked through
    :class:`EndCheckedReader`. The walk must stop at the end-of-archive marker,
    only zeros may follow it, each gzip member's header, CRC32 and ISIZE must
    check, only another gzip member or zero padding may follow one, and there
    may be at most 10,000 of them; anything else is
    :class:`ArchiveUnreadableError`.

    A member at, or under, the reserved generation-marker root name is left out
    and counted: a backup stored before the name was reserved can
    carry one, and refusing it would leave that backup unrestorable. Its data is
    still read, and counted, so data that does not read is refused as any
    member's is. Returns how many members were left out.
    """

    total = 0
    dropped = 0
    try:
        with (
            archive_read_errors_as_verdicts(),
            GzipReader(open(archive, "rb")) as gz,
            tarfile.TarFile(
                fileobj=(
                    stream := EndCheckedReader(
                        CappedReader(gz, max_bytes),
                        header_limits=STORAGE_HEADER_LIMITS,
                    )
                ),
                mode="r",
                tarinfo=HeaderCheckedTarInfo,
                stream=True,
            ) as tar,
        ):
            for read in stream.members(tar):
                # Read without the tar root prefix, judged and filtered, then
                # renamed to where it lands: both the reserved decision and the
                # extraction use that normalised name.
                member = without_tar_root_prefix(read)
                if member is None:
                    continue
                refuse_unrestorable_member(member)
                with (
                    _name_too_long_refused(member.name),
                    _named_both_ways_refused(member.name),
                ):
                    safe = _plain_member_filter(member, str(dest))
                    safe = safe.replace(name=posixpath.normpath(safe.name), deep=False)
                    if is_reserved_root_member(safe.name):
                        dropped += 1
                        total = _drain_member_capped(tar, safe, total, max_bytes)
                        continue
                    total = _extract_member_capped(tar, safe, dest, total, max_bytes)
            for _zeros in stream.read_past_end_marker():
                pass
    except tarfile.FilterError as exc:
        raise ArchiveUnreadableError(
            f"archive holds a member that cannot be restored: {exc}"
        ) from exc
    return dropped


def _extract_member_capped(
    tar: tarfile.TarFile,
    safe: tarfile.TarInfo,
    dest: Path,
    total: int,
    max_bytes: int,
) -> int:
    """Extract one already-filtered member, counting drained file bytes.

    A file member's body is drained in bounded chunks and written out; the running
    decompressed total is checked after every chunk so a single high-ratio member
    aborts mid-write rather than being fully materialized first. Writing the body by
    hand bypasses ``tar.extract``, so the member's sanitized mode/mtime are reapplied
    afterwards. A directory member carries no body, so it extracts through the
    filter with no contribution to the count. Returns the updated running total.
    ``safe`` has passed :func:`_plain_member_filter` already.
    """

    target = dest / safe.name
    _make_directories(target.parent)
    if not safe.isfile():
        tar.extract(safe, dest, filter="data")
        return total
    handle = tar.extractfile(safe)
    if handle is None:  # pragma: no cover - a file member always yields a handle
        return total
    with handle, open(target, "wb") as out:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            total = _counted(total, chunk, max_bytes)
            out.write(chunk)
    # Streaming the body by hand drops the member metadata that ``tar.extract``
    # would apply, so restore the sanitized mode/mtime ourselves.
    os.chmod(target, safe.mode)
    os.utime(target, (safe.mtime, safe.mtime))
    return total


def _make_directories(directory: Path) -> None:
    """``directory.mkdir(parents=True, exist_ok=True)``, one level at a time.

    ``Path.mkdir`` and ``os.makedirs`` recurse once for each missing directory,
    so a member about 1,000 directories deep would raise ``RecursionError``.
    The restore walk reports that error as an unreadable archive only from
    ``tarfile``'s header read, so one raised here would escape the walk raw.
    """

    pending = [directory]
    while pending:
        try:
            pending[-1].mkdir()
        except FileNotFoundError:
            pending.append(pending[-1].parent)  # its parent first
            continue
        except OSError:
            if not pending[-1].is_dir():
                raise
        pending.pop()


def _drain_member_capped(
    tar: tarfile.TarFile, safe: tarfile.TarInfo, total: int, max_bytes: int
) -> int:
    """Read a left-out member's data and drop it, counting the bytes.

    A directory member carries no data. Returns the updated running total.
    """

    handle = tar.extractfile(safe) if safe.isfile() else None
    if handle is None:
        return total
    with handle:
        while chunk := handle.read(_CHUNK):
            total = _counted(total, chunk, max_bytes)
    return total


def _counted(total: int, chunk: bytes, max_bytes: int) -> int:
    """``total`` plus ``chunk``'s length, refused past ``max_bytes``."""

    total += len(chunk)
    if total > max_bytes:
        raise ArchiveTooLargeError(
            f"restore archive exceeds {max_bytes} decompressed bytes"
        )
    return total


@_translating_io_faults_on(WorkingSetView)
class _FsWorkingSetView(WorkingSetView):
    """Pinned read-only view of a working set for the fs adapter.

    Acquires an active-reader lease on ``__aenter__`` and resolves the snapshot
    directory once. All reads go through the pinned path; a concurrent publish
    cannot change what this view sees. ``__aexit__`` releases the lease.
    """

    def __init__(
        self,
        storage: FsStorage,
        community_id: CommunityId,
        server_id: ServerId,
    ) -> None:
        self._storage = storage
        self._community_id = community_id
        self._server_id = server_id
        self._pinned: Path | None = None
        self._release: Callable[[], None] | None = None

    async def __aenter__(self) -> WorkingSetView:
        link = self._storage._current_link(self._community_id, self._server_id)
        if not link.is_symlink():
            # Unpublished server — no snapshot to pin.
            self._pinned = None
            return self
        pinned, release = await _acquire_off_loop(
            _release_orphaned_lease,
            self._storage._lease_current,
            self._community_id,
            self._server_id,
        )
        self._pinned = pinned
        self._release = release
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        if self._release is not None:
            self._release()
            self._release = None

    async def list_dir(self, rel_path: RelPath) -> list[DirEntry]:
        if self._pinned is None:
            if not rel_path.parts:
                return []
            raise NotFoundError(f"directory not found: {rel_path.value!r}")
        return await self._storage._read_leased(
            self._pinned, self._list_dir_sync, rel_path
        )

    def _list_dir_sync(self, rel_path: RelPath) -> list[DirEntry]:
        assert self._pinned is not None
        target = self._storage._safe_read_target(self._pinned, rel_path)
        # The listing IS the existence check, for the same reason it is in
        # ``FsStorage._list_dir``: the view's lease pins the snapshot
        # DIRECTORY, and ``delete_dir`` removes a subtree inside that very
        # directory, so a pre-check here would leave the same window. The body is
        # shared so the view cannot drift from ``_list_dir`` on any of it --
        # including how a vanished child is reported and how a
        # symlink child is described.
        return _list_entries(target, f"directory not found: {rel_path.value!r}")

    async def pruned(self) -> bool:
        return await asyncio.to_thread(self._pruned_sync)

    def _pruned_sync(self) -> bool:
        # Without the server lock, which the prune holds across its whole pack. The
        # link is read before the generation: the prune advances the generation
        # before it unlinks ``current``.
        if self._storage._current_link(
            self._community_id, self._server_id
        ).is_symlink():
            return False
        server_root = self._storage._server_root(self._community_id, self._server_id)
        return self._storage._read_generation(server_root) > 0

    def open_file_stream(self, rel_path: RelPath) -> ByteStream:
        if self._pinned is None:
            raise NotFoundError(f"file not found: {rel_path.value!r}")
        # Resolve the target synchronously (the pinned path is stable). Reads go
        # through the read-side resolve so the view refuses a symlink component
        # exactly as the unpinned read paths do.
        target = self._storage._safe_read_target(self._pinned, rel_path)
        return _leased_file_stream(
            functools.partial(self._open_leased, self._pinned, target, rel_path.value)
        )

    async def _open_leased(
        self, pinned: Path, target: Path, rel: str
    ) -> tuple[io.BufferedReader, Callable[[], None]]:
        """Open ``target`` under a lease of the stream's own on ``pinned``.

        The stream's lease, not the view's, covers it to the end of its close: a
        consumer cancelled during the close exits the view, releasing the view's
        lease, while the close still runs. It is taken on the loop
        while the view's lease still pins ``pinned``, and covers the open on its
        thread too. A caller cancelled during the open hands the lease
        to the open, as :meth:`FsStorage.open_file_stream`'s does: a late handle is
        closed before the lease is released, and an open that fails releases it.
        """

        self._storage._acquire_lease(pinned)
        release = self._storage._lease_release(pinned)
        try:
            return await _acquire_off_loop(
                _close_orphaned_read,
                _open_releasing_on_fault,
                release,
                target,
                f"file not found: {rel!r}",
            )
        except asyncio.CancelledError:
            raise  # the still-running open owns the lease
        except BaseException:
            release()  # the open was refused, or already released it as it failed
            raise
