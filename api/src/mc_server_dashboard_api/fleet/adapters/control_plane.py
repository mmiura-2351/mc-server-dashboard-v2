"""Control-plane command routing shared by the gRPC servicer and the Port.

The control plane sends an ``ApiCommand`` on a Worker's live outbound stream and
awaits the correlated ``CommandResult`` (CONTROL_PLANE.md Sections 3, 5). Two
pieces of mutable state make that possible and are shared between the servicer
(which owns the streams) and the :class:`ControlPlane` adapter (which callers
use):

- **per-worker outbound queues** — one ``asyncio.Queue`` per *current* session;
  the servicer's ``Session`` generator drains its queue and yields each
  ``ApiMessage`` onto that Worker's stream. A reconnect replaces the queue, so a
  command always rides the live session.
- **a pending-correlation map** — ``command_id`` -> ``Future``; the servicer
  resolves the future when the matching ``CommandResult`` arrives on the inbound
  stream, unblocking :meth:`GrpcControlPlane.dispatch`.

Only this adapter and the servicer touch grpcio / the generated stubs; the
domain Port stays transport-free (ARCHITECTURE.md Section 2.1).
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import logging
import math
import uuid

from google.protobuf.duration_pb2 import Duration
from google.protobuf.timestamp_pb2 import Timestamp

from mc_server_dashboard_api.core.adapters.database import (
    is_transient_database_error,
)
from mc_server_dashboard_api.fleet.domain.clock import Clock
from mc_server_dashboard_api.fleet.domain.control_plane import (
    EXPIRY_MARGIN_SECONDS,
    CloseBedrockTunnelCommand,
    Command,
    CommandResult,
    CommandResultCode,
    CommandTimedOutError,
    ControlPlane,
    EditFileCommand,
    FileAccessReason,
    FileEntry,
    FileEntryKind,
    FileListing,
    HydrateCommand,
    LaunchMode,
    ListFilesCommand,
    OpenBedrockTunnelCommand,
    ReadFileCommand,
    ReclaimDeletedServerCommand,
    RestartServerCommand,
    ServerCommandCommand,
    SessionEndedError,
    SnapshotCommand,
    StartServerCommand,
    StopServerCommand,
    TransferFailureReason,
    TunnelDialCommand,
    WorkerNotConnectedError,
)
from mc_server_dashboard_api.fleet.domain.late_snapshot_sink import (
    LateSnapshotResultSink,
)
from mc_server_dashboard_api.fleet.domain.late_stop_sink import LateStopResultSink
from mc_server_dashboard_api.fleet.domain.registry import SessionToken
from mc_server_dashboard_api.fleet.domain.value_objects import DriverKind, WorkerId
from mcsd.controlplane.v1 import control_plane_pb2 as pb

_LOG = logging.getLogger(__name__)

# A Worker's answer to a command, with the instant the servicer read it off the
# stream (issue #4117).
_Answer = tuple[pb.CommandResult, dt.datetime]

# A final snapshot's record: the Worker it was dispatched to, its server, and the
# hold it settles (``SnapshotCommand.hold``, issue #4081).
_SnapshotRecord = tuple[WorkerId, str, dt.datetime | None]

# A stop's record: the Worker it was dispatched to, and its server (issue #3736).
_StopRecord = tuple[WorkerId, str]

# The largest encoded control-plane message either side sends or accepts,
# inclusive (CONTROL_PLANE.md Section 3.1). It is the file cap (MAX_EDIT_BYTES,
# 4 MiB) plus 64 KiB for the envelope and the path, so an EditFile command or a
# ReadFile result at exactly the cap fits. The Worker holds the same number; both
# are pinned to proto/contract/control_plane_limits.json by a test on each side.
MAX_MESSAGE_BYTES = 4 * 1024 * 1024 + 64 * 1024


def _widest_expiry(budget: float) -> Duration:
    """An expiry at least as wide, encoded, as any stamp a ``budget`` dispatch gets.

    A command's expires_after is stamped when it is sent, so the size gate, which
    runs at dispatch, counts this in its place. A real stamp is shorter than the
    budget, so its seconds never encode wider, and its nanos are at most these.
    """

    return Duration(seconds=math.ceil(budget), nanos=999_999_999)


# The commands whose over-limit refusal is the file API's own "too large" answer.
_FILE_COMMANDS = frozenset({"read_file", "edit_file", "list_files"})


class StaleSessionError(RuntimeError):
    """Raised when ``open_session`` receives a token older than the latest opened.

    Defense-in-depth against the reconnect race (issue #1694): a stale session
    that resumes its DB awaits after a newer session already opened must not
    overwrite the current outbound queue.
    """

    def __init__(self, worker_id: str, session: int) -> None:
        super().__init__(
            f"worker {worker_id}: session {session} is stale "
            "(a newer session was already opened)"
        )
        self.worker_id = worker_id
        self.session = session


# Map the domain driver kind to the wire enum at the transport edge (the servers
# context's underscore spelling is mapped to ``DriverKind`` upstream; here we go
# from ``DriverKind`` to the proto enum).
_DRIVER_TO_PROTO: dict[DriverKind, "pb.ExecutionDriverKind.ValueType"] = {
    DriverKind.CONTAINER: pb.EXECUTION_DRIVER_KIND_CONTAINER,
}

# Map the domain launch mode to the wire enum (issue #307). FORGE_ARGSFILE and
# NEOFORGE_ARGSFILE drive the Worker's supervised-installer-then-args-file launch
# (issues #305/#306, #4986).
_LAUNCH_MODE_TO_PROTO: dict[LaunchMode, "pb.LaunchMode.ValueType"] = {
    LaunchMode.JAR: pb.LAUNCH_MODE_JAR,
    LaunchMode.FORGE_ARGSFILE: pb.LAUNCH_MODE_FORGE_ARGSFILE,
    LaunchMode.NEOFORGE_ARGSFILE: pb.LAUNCH_MODE_NEOFORGE_ARGSFILE,
}

# Map the wire failure code onto the domain result code (CONTROL_PLANE.md 7).
_CODE_FROM_PROTO: dict[int, CommandResultCode] = {
    pb.COMMAND_ERROR_CODE_SERVER_NOT_FOUND: CommandResultCode.SERVER_NOT_FOUND,
    pb.COMMAND_ERROR_CODE_INVALID_STATE: CommandResultCode.INVALID_STATE,
    pb.COMMAND_ERROR_CODE_DRIVER_UNAVAILABLE: CommandResultCode.DRIVER_UNAVAILABLE,
    pb.COMMAND_ERROR_CODE_FILE_ACCESS_DENIED: CommandResultCode.FILE_ACCESS_DENIED,
    pb.COMMAND_ERROR_CODE_TRANSFER_FAILED: CommandResultCode.TRANSFER_FAILED,
    pb.COMMAND_ERROR_CODE_INTERNAL: CommandResultCode.INTERNAL,
    pb.COMMAND_ERROR_CODE_PORT_CONFLICT: CommandResultCode.PORT_CONFLICT,
    pb.COMMAND_ERROR_CODE_IMAGE_MISSING: CommandResultCode.IMAGE_MISSING,
    pb.COMMAND_ERROR_CODE_BUSY: CommandResultCode.BUSY,
    pb.COMMAND_ERROR_CODE_COMMAND_DROPPED: CommandResultCode.COMMAND_DROPPED,
    pb.COMMAND_ERROR_CODE_SERVER_PROPERTIES_UNREADABLE: (
        CommandResultCode.SERVER_PROPERTIES_UNREADABLE
    ),
    pb.COMMAND_ERROR_CODE_EXPIRED: CommandResultCode.EXPIRED,
    pb.COMMAND_ERROR_CODE_UNAVAILABLE: CommandResultCode.UNAVAILABLE,
    pb.COMMAND_ERROR_CODE_WORKING_SET_TORN: CommandResultCode.WORKING_SET_TORN,
}

# Map the wire file-access reason onto the domain reason (issue #548). An
# unrecognized value (an UNSPECIFIED, or a future reason an older API does not
# know) falls back to UNSPECIFIED, the generic path denial.
_FILE_ACCESS_REASON_FROM_PROTO: dict[int, FileAccessReason] = {
    pb.FILE_ACCESS_REASON_IS_A_DIRECTORY: FileAccessReason.IS_A_DIRECTORY,
    pb.FILE_ACCESS_REASON_NOT_A_DIRECTORY: FileAccessReason.NOT_A_DIRECTORY,
    pb.FILE_ACCESS_REASON_SYMLINK_REFUSED: FileAccessReason.SYMLINK_REFUSED,
    pb.FILE_ACCESS_REASON_PAYLOAD_TOO_LARGE: FileAccessReason.PAYLOAD_TOO_LARGE,
}

# Map the wire transfer-failure reason onto the domain reason (issue #3976). An
# unrecognized value falls back to UNSPECIFIED, a failure the Worker did not name.
_TRANSFER_FAILURE_REASON_FROM_PROTO: dict[int, TransferFailureReason] = {
    pb.TRANSFER_FAILURE_REASON_MEMBER_NAME_REFUSED: (
        TransferFailureReason.MEMBER_NAME_REFUSED
    ),
    pb.TRANSFER_FAILURE_REASON_WORKING_SET_CORRUPT: (
        TransferFailureReason.WORKING_SET_CORRUPT
    ),
}

# Map the wire entry kind onto the domain kind (issue #3359). An unrecognized
# value (UNSPECIFIED, or a kind this API does not know) is OTHER, which nothing
# offers to open.
_FILE_ENTRY_KIND_FROM_PROTO: dict[int, FileEntryKind] = {
    pb.FILE_ENTRY_KIND_FILE: FileEntryKind.FILE,
    pb.FILE_ENTRY_KIND_DIRECTORY: FileEntryKind.DIRECTORY,
    pb.FILE_ENTRY_KIND_SYMLINK: FileEntryKind.SYMLINK,
}


class ControlPlaneState:
    """Shared command-routing state between the servicer and the Port.

    One instance is created in the wiring layer and handed to both the servicer
    (to register sessions and resolve results) and :class:`GrpcControlPlane` (to
    dispatch). Mutations are synchronous, non-blocking dict operations on the one
    asyncio event loop, so no lock is needed under cooperative scheduling.

    ``late_snapshot_sink`` is the optional write-back for a final-snapshot result
    that arrives after its dispatch timed out or was cancelled and discarded the
    pending future (#891/#901): the held assignment is released immediately rather
    than waiting out the reconciler grace. Left ``None`` in tests that only
    exercise dispatch.

    ``late_stop_sink`` is the optional write-back for an ``EXPIRED`` answer to a
    stop that arrives after its dispatch timed out or was cancelled (issue #3736):
    the stop counts as refused, so the reconciler replays it after the short
    refused-stop grace. Only the server's latest stop dispatch is credited: a stop
    or final-snapshot dispatch of the server drops every older stop's record.
    """

    def __init__(
        self,
        *,
        late_snapshot_sink: LateSnapshotResultSink | None = None,
        late_stop_sink: LateStopResultSink | None = None,
    ) -> None:
        self._outbound: dict[WorkerId, asyncio.Queue[pb.ApiMessage]] = {}
        # worker -> the SessionToken that currently owns its outbound stream. A
        # reconnect replaces it, so a stale session's delayed teardown can be
        # told apart from the current one (mirrors close_session's queue-identity
        # guard; CONTROL_PLANE.md Section 4.4).
        self._sessions: dict[WorkerId, SessionToken] = {}
        # command_id -> (owning worker, result future, deadline). The worker is
        # tracked so a disconnect can fail exactly that worker's in-flight commands
        # fast, instead of letting them wait out the full command timeout. The
        # deadline is the event-loop time the caller stops waiting at, from which
        # the command's expiry is stamped when it is sent (issue #3305); None for a
        # command that never expires: a fire-and-forget one, which nothing waits
        # for, and a final snapshot, which must run however late.
        self._pending: dict[
            str,
            tuple[WorkerId, asyncio.Future[_Answer], float | None],
        ] = {}
        # command_id -> (dispatched worker, server id, hold) for an IN-FLIGHT
        # snapshot command (issue #891). Held only while the future is pending so a
        # timeout or cancellation can promote the entry to ``_late_snapshots``; a
        # normal resolution drops it.
        self._snapshot_servers: dict[str, _SnapshotRecord] = {}
        # command_id -> (dispatched worker, server id, hold) for a SNAPSHOT whose
        # pending future was discarded on a dispatch timeout or cancellation
        # (#891/#901). A late CommandResult for it arrives unmatched (the future is
        # gone); this record lets :meth:`resolve` recognise it as a held
        # final-snapshot result and release the assignment via
        # ``late_snapshot_sink`` instead of dropping it. Bounded: only
        # timed-out/cancelled snapshots land here, and each entry is popped when its
        # late result arrives (a fresh uuid4 command_id never collides).
        self._late_snapshots: dict[str, _SnapshotRecord] = {}
        # command_id -> (dispatched worker, server id, hold) for a late
        # final-snapshot result whose release is being written (issue #4023). The
        # record moves here from ``_late_snapshots`` as the result arrives, so it no
        # longer counts as outstanding, and stays until the write commits: a write
        # that fails because the database is down is retried with the same result
        # (issue #3614), and the retry must still find the record. The servicer
        # drops it with a result it gives up on (:meth:`forget_late_result`).
        self._clearing_snapshots: dict[str, _SnapshotRecord] = {}
        self._late_snapshot_sink = late_snapshot_sink
        # command_id -> (dispatched worker, server id) for an IN-FLIGHT stop, and
        # for a stop whose pending future was discarded on a dispatch timeout or
        # cancellation (issue #3736). They mirror ``_snapshot_servers`` and
        # ``_late_snapshots``, so a late ``EXPIRED`` answer to the stop reaches
        # ``late_stop_sink``. A stop or final-snapshot dispatch of the server drops
        # the late records of its older stops.
        self._stop_servers: dict[str, _StopRecord] = {}
        self._late_stops: dict[str, _StopRecord] = {}
        self._late_stop_sink = late_stop_sink
        # Monotonic high-water mark of the latest session token opened per worker
        # (issue #1694). A stale session that resumes its awaits after a newer one
        # already called open_session is refused, preventing it from overwriting the
        # current outbound queue.
        self._latest_opened: dict[WorkerId, SessionToken] = {}

    def set_late_snapshot_sink(self, sink: LateSnapshotResultSink) -> None:
        """Bind the late-snapshot sink after construction (issue #891).

        The wiring builds this state first (the GrpcControlPlane adapter and the
        servers-backed sink both depend on it transitively), so the sink is injected
        once it exists rather than passed at construction. Tests that exercise the
        sink path can pass it via the constructor instead.
        """

        self._late_snapshot_sink = sink

    def open_session(
        self, worker_id: WorkerId, session: SessionToken
    ) -> asyncio.Queue[pb.ApiMessage]:
        """Register a fresh outbound queue for ``worker_id`` and return it.

        A reconnect replaces any prior queue, so the latest session owns the
        Worker's outbound stream. ``session`` is recorded as the current owner so
        :meth:`fail_worker_pending` can ignore a stale session's teardown.

        Every command a PRIOR session of the worker still tracks is retired here,
        exactly as that session's disconnect would (issue #891, issue #3491): a new
        session supersedes the old one, and ``fail_worker_pending`` is
        session-guarded, so the old session's delayed teardown skips it on a fast
        reconnect. Its commands' results can no longer arrive — the old stream is
        gone and its Worker-side transfers died with its ctx, though the data plane
        may still commit a body it already holds (issue #4004) — so their waiting
        callers fail now with :class:`WorkerNotConnectedError`, and their snapshot
        records go with them: an in-flight one can then never be promoted to a
        late-snapshot record nothing would consume, which would hold the server's
        stop convergence in flight for as long as the new session lives. Every
        command still tracked for the worker at this point belongs to a prior
        session, because a dispatch reads the current queue and registers its
        command without yielding.
        """

        if session < self._latest_opened.get(worker_id, session):
            raise StaleSessionError(worker_id.value, session)
        self._latest_opened[worker_id] = session
        self._retire_worker_commands(
            worker_id, WorkerNotConnectedError(worker_id.value)
        )
        queue: asyncio.Queue[pb.ApiMessage] = asyncio.Queue()
        self._outbound[worker_id] = queue
        self._sessions[worker_id] = session
        return queue

    def close_session(
        self, worker_id: WorkerId, queue: asyncio.Queue[pb.ApiMessage]
    ) -> None:
        """Drop ``worker_id``'s outbound queue if it is still the current one.

        A stale session's teardown that no longer owns the current queue is
        ignored, mirroring the registry's reconnect-race handling
        (CONTROL_PLANE.md Section 4.4).
        """

        if self._outbound.get(worker_id) is queue:
            del self._outbound[worker_id]
            self._sessions.pop(worker_id, None)

    def register_pending(
        self,
        command_id: str,
        worker_id: WorkerId,
        *,
        snapshot_server_id: str | None = None,
        hold: dt.datetime | None = None,
        stop_server_id: str | None = None,
        budget: float | None = None,
    ) -> asyncio.Future[_Answer]:
        """Create and track a future awaiting the result for ``command_id``.

        The future resolves to the result and the instant the servicer read it
        (:meth:`resolve`).

        ``worker_id`` is the worker the command was dispatched to, recorded so
        :meth:`fail_worker_pending` can fail it on that worker's disconnect.

        ``snapshot_server_id`` is set only for a snapshot command and names the
        target server; it is retained on a timeout or cancellation so a late
        result can be matched to the held assignment (#891/#901). ``hold`` is
        retained with it, and goes with a late result to the sink, which tells
        the hold the snapshot settles from a newer one (issue #4081).

        ``stop_server_id`` is set only for a stop command and names the target
        server; it is retained on a timeout or cancellation so a late ``EXPIRED``
        answer can be credited to the stop (issue #3736). A stop or a final
        snapshot of a server is its newest attempt, so registering one drops the
        late records of the server's older stops: their answers no longer say that
        nothing is in flight.

        ``budget`` is how long, from now, the caller waits for the result. It is
        kept as a deadline so :meth:`stamp_expiry` can tell the Worker how long it
        may still hold the command (issue #3305). ``None`` means the command never
        expires: nothing waits for it (a fire-and-forget command), or it must run
        however late (a final snapshot).
        """

        loop = asyncio.get_running_loop()
        future: asyncio.Future[_Answer] = loop.create_future()
        deadline = None if budget is None else loop.time() + budget
        self._pending[command_id] = (worker_id, future, deadline)
        attempted = snapshot_server_id if stop_server_id is None else stop_server_id
        if attempted is not None:
            for older in [
                cid for cid, (_, sid) in self._late_stops.items() if sid == attempted
            ]:
                del self._late_stops[older]
        if snapshot_server_id is not None:
            self._snapshot_servers[command_id] = (worker_id, snapshot_server_id, hold)
        if stop_server_id is not None:
            self._stop_servers[command_id] = (worker_id, stop_server_id)
        return future

    def discard_pending(self, command_id: str) -> None:
        """Stop tracking ``command_id`` (on timeout or cancellation).

        For a SNAPSHOT command (issue #891), retain a (worker, server) record so a
        late ``CommandResult`` — a failure, canonically a ``TRANSFER_FAILED`` once
        the worker's transfer bound aborts a final-snapshot upload after the API
        abandoned the future (#874/#890) but potentially any failure, or a late
        SUCCESS — is recognised in :meth:`resolve` and used to release the held
        assignment immediately. A STOP command keeps a (worker, server) record the
        same way, so a late ``EXPIRED`` answer is credited to it (issue #3736).
        Other commands carry no such state, so they are simply forgotten.
        """

        self._pending.pop(command_id, None)
        snapshot = self._snapshot_servers.pop(command_id, None)
        if snapshot is not None:
            self._late_snapshots[command_id] = snapshot
        stop = self._stop_servers.pop(command_id, None)
        if stop is not None:
            self._late_stops[command_id] = stop

    async def resolve(
        self,
        command_id: str,
        worker_id: WorkerId,
        result: pb.CommandResult,
        *,
        received_at: dt.datetime,
        retry: bool = False,
    ) -> None:
        """Resolve the future waiting on ``command_id`` with ``result``.

        ``received_at`` is the instant the servicer read ``result`` off the
        stream (issue #4117); the future carries it with the result, and so does
        a late final-snapshot result on its way to the sink.

        A result for an unknown/already-resolved command is ignored, so a late
        or duplicate ``CommandResult`` never crashes the inbound loop — except a
        late final-snapshot result, which :meth:`_clear_on_late_snapshot` uses to
        release the held assignment immediately (issue #891), and a late
        ``EXPIRED`` answer to a stop, which :meth:`_credit_late_stop` records as
        the stop's refusal (issue #3736). Async only for that
        late-snapshot seam (the sink write is awaited like the status sink); the
        common match path stays synchronous, non-blocking dict work.

        ``worker_id`` is the worker that reported the result. A result from a
        worker that does not own the command is dropped with a warning and the
        command is left in flight to time out normally, mirroring the status
        sink's non-owning-worker guard (defense-in-depth, issue #789). A fresh
        uuid4 ``command_id`` is never shared across workers, so this only fires
        on a forged report; the owning worker's later result still resolves.

        ``retry`` marks the servicer's retry of a result whose earlier attempt
        failed; it reaches the late-snapshot sink (issue #4062).
        """

        entry = self._pending.get(command_id)
        if entry is None:
            # No pending future: either an already-resolved/forged command, or a
            # late result of a final snapshot (#891/#901) or a stop (#3736) whose
            # dispatch timed out or was cancelled.
            self._credit_late_stop(command_id, worker_id, result, received_at)
            await self._clear_on_late_snapshot(
                command_id, worker_id, result, received_at=received_at, retry=retry
            )
            return
        owning_worker, future, _ = entry
        if owning_worker != worker_id:
            _LOG.warning(
                "dropping command result from non-owning worker",
                extra={
                    "command_id": command_id,
                    "reporting_worker_id": worker_id.value,
                    "owning_worker_id": owning_worker.value,
                },
            )
            return
        del self._pending[command_id]
        snapshot = self._snapshot_servers.pop(command_id, None)
        stop = self._stop_servers.pop(command_id, None)
        if not future.done():
            future.set_result((result, received_at))
            return
        # The future was cancelled by asyncio.wait_for between the cancellation
        # and discard_pending running (issue #1996). Promote the snapshot record
        # so the late-snapshot sink can release the held assignment, and the stop
        # record so a late EXPIRED is credited (issue #3736).
        if future.cancelled() and stop is not None:
            self._late_stops[command_id] = stop
            self._credit_late_stop(command_id, worker_id, result, received_at)
        if future.cancelled() and snapshot is not None:
            self._late_snapshots[command_id] = snapshot
            await self._clear_on_late_snapshot(
                command_id, worker_id, result, received_at=received_at, retry=retry
            )

    def _credit_late_stop(
        self,
        command_id: str,
        worker_id: WorkerId,
        result: pb.CommandResult,
        received_at: dt.datetime,
    ) -> None:
        """Record a late ``EXPIRED`` answer to a stop as its refusal (issue #3736).

        Acts only when ``command_id`` is a stop whose dispatch timed out or was
        cancelled and that is still the server's latest stop dispatch (its record
        survives in ``_late_stops``). A report from any worker other than the one
        the stop was dispatched to leaves the record and is ignored (the #789
        ownership guard). Any other answer consumes the record and is dropped, as
        before: only ``EXPIRED`` proves that the stop was never applied.
        """

        stop = self._late_stops.get(command_id)
        if stop is None:
            return
        dispatched_worker, server_id = stop
        if dispatched_worker != worker_id:
            _LOG.warning(
                "dropping late stop result from non-owning worker",
                extra={
                    "command_id": command_id,
                    "reporting_worker_id": worker_id.value,
                    "dispatched_worker_id": dispatched_worker.value,
                },
            )
            return
        del self._late_stops[command_id]
        if (
            self._late_stop_sink is not None
            and _to_result(result).code is CommandResultCode.EXPIRED
        ):
            self._late_stop_sink.record_late_expired_stop(
                server_id=server_id, received_at=received_at
            )

    async def _clear_on_late_snapshot(
        self,
        command_id: str,
        worker_id: WorkerId,
        result: pb.CommandResult,
        *,
        received_at: dt.datetime,
        retry: bool,
    ) -> None:
        """Release a held assignment on a late final-snapshot result (#891).

        Acts only when ``command_id`` is a snapshot whose dispatch timed out or
        was cancelled (its record survives in ``_late_snapshots``, or in
        ``_clearing_snapshots`` for a held retry); any other unmatched result is
        dropped, as before. The #789 ownership guard: the
        reporting worker must be the worker the snapshot was dispatched to — a
        report from any other worker
        leaves the record in place and is ignored, so a forged late result cannot
        clear the assignment. The guarded clear at the servers seam re-checks
        ``assigned_worker_id == worker_id``, so a row a racing start re-placed is
        left untouched (defense-in-depth). On a SUCCESS publication is confirmed, so
        the upload is done and there is no late publish for the #847 guard to fight.
        On a failure, canonically a ``TRANSFER_FAILED`` once the worker's transfer
        bound aborts the upload (#874/#890) but potentially any failure, the worker
        command is terminal, but whether the API already published the snapshot is
        unconfirmed.

        The Worker's failure detail rides along with the outcome (issue #2766): it
        is the only text that names why the snapshot failed, and this is the seam
        where it would otherwise be dropped, leaving the consumer to guess a cause.
        So does the result's code: a late ``BUSY`` or ``UNAVAILABLE`` keeps the
        held assignment rather than releasing it (issue #3697). And its transfer
        failure reason: a late ``WORKING_SET_CORRUPT`` marks the released server
        held on the Worker (issue #3204).

        The record is kept, no longer outstanding, until the release is written
        (issue #4023). A write that fails because the database is down leaves it
        for the servicer's held retry of this result, which applies the release as
        this attempt would have, and announces it even if this attempt's commit
        landed unanswered (``retry``, issue #4062). The record's hold goes with
        it, so the retry leaves a newer hold of the server on the same Worker
        alone (issue #4081). Any other failure drops it, with the result. So does
        the servicer when it drops the result itself (:meth:`forget_late_result`).
        """

        snapshot = self._late_snapshots.get(command_id)
        if snapshot is None:
            snapshot = self._clearing_snapshots.get(command_id)
        if snapshot is None:
            return
        dispatched_worker, server_id, hold = snapshot
        if dispatched_worker != worker_id:
            _LOG.warning(
                "dropping late snapshot result from non-owning worker",
                extra={
                    "command_id": command_id,
                    "reporting_worker_id": worker_id.value,
                    "dispatched_worker_id": dispatched_worker.value,
                },
            )
            return
        self._late_snapshots.pop(command_id, None)
        if self._late_snapshot_sink is None:
            return
        self._clearing_snapshots[command_id] = snapshot
        # The session can end during the write and drop the record, so it is only
        # ever popped from here on.
        answer = _to_result(result)
        try:
            await self._late_snapshot_sink.clear_held_assignment_on_late_snapshot(
                server_id=server_id,
                worker_id=worker_id.value,
                code=answer.code,
                message=_failure_detail(result),
                transfer_failure_reason=answer.transfer_failure_reason,
                received_at=received_at,
                retry=retry,
                hold=hold,
            )
        except Exception as exc:
            if not is_transient_database_error(exc):
                self._clearing_snapshots.pop(command_id, None)
            raise
        self._clearing_snapshots.pop(command_id, None)

    def forget_late_result(self, command_id: str) -> None:
        """Drop the record a dropped late final-snapshot result kept (issue #4039).

        :meth:`_clear_on_late_snapshot` keeps the record when the release's write
        fails because the database is down, for the servicer's held retry of the
        result. The servicer calls this when it drops the result instead, as
        failing for its own reason, so the session that stays up holds no record
        a duplicate of the result would release again.
        """

        self._clearing_snapshots.pop(command_id, None)

    def fail_worker_pending(
        self, worker_id: WorkerId, session: SessionToken, error: BaseException
    ) -> None:
        """Fail every in-flight command awaiting ``worker_id`` with ``error``.

        Invoked when the worker's session ends: its outbound stream is gone, so a
        pending command can never be answered. Failing fast (rather than waiting
        out the command timeout) unblocks awaiters with a typed
        :class:`WorkerNotConnectedError` immediately (CONTROL_PLANE.md 4.4).

        Guarded by ``session`` like :meth:`close_session`: a delayed teardown of a
        stale session that no longer owns ``worker_id``'s outbound stream is
        ignored, so it cannot spuriously fail a NEW session's in-flight futures
        after a reconnect (CONTROL_PLANE.md Section 4.4, reconnect race).
        """

        if self._sessions.get(worker_id) != session:
            return
        self._retire_worker_commands(worker_id, error)

    def _retire_worker_commands(
        self, worker_id: WorkerId, error: BaseException
    ) -> None:
        """Fail and forget every command tracked for one ended worker session."""

        for command_id in [
            cid for cid, (wid, _, _) in self._pending.items() if wid == worker_id
        ]:
            _, future, _ = self._pending.pop(command_id)
            # The worker's session is gone, so a snapshot it was running died with
            # its ctx (no late result will arrive, issue #847 DISCONNECT) — drop the
            # in-flight record so it is not promoted to a stale late-snapshot entry.
            # A stop queued for it was discarded with the stream, so it goes too.
            self._snapshot_servers.pop(command_id, None)
            self._stop_servers.pop(command_id, None)
            if not future.done():
                future.set_exception(error)
        # Drop any already-promoted late-snapshot records for this worker too: its
        # session ended, so no late result will arrive to consume them. Clearing
        # them keeps the map from accreting one entry per disconnect-after-timeout
        # (issue #891), and a leftover would hold the server's stop convergence in
        # flight for good (issue #3491). A record kept for a held retry goes too:
        # the hold ends with the session (issue #4023).
        for records in (self._late_snapshots, self._clearing_snapshots):
            for command_id in [
                cid for cid, (wid, _, _) in records.items() if wid == worker_id
            ]:
                del records[command_id]
        # A timed-out stop still queued in the server's lane is discarded with the
        # session, so no late answer will come for it either (issue #3736).
        for command_id in [
            cid for cid, (wid, _) in self._late_stops.items() if wid == worker_id
        ]:
            del self._late_stops[command_id]

    def discard_if_stale(self, command_id: str) -> bool:
        """Return True when ``command_id``'s dispatch was abandoned (issue #1697).

        A command whose ``correlation_id`` has no entry in ``_pending`` was
        abandoned (timeout or cancellation). The Session generator calls this
        before yielding a dequeued ``ApiMessage`` so stale commands are dropped
        instead of being replayed when a stalled worker reader resumes.

        Also cleans up any promoted late-snapshot or late-stop record for the
        command so a stale message that carried a final-snapshot or stop payload
        does not leave an orphan entry in ``_late_snapshots`` or ``_late_stops``.
        """

        if command_id in self._pending:
            return False
        self._late_snapshots.pop(command_id, None)
        self._late_stops.pop(command_id, None)
        return True

    def stamp_expiry(self, msg: pb.ApiMessage) -> bool:
        """Stamp the command's expiry as it is sent; False if it is too late to send.

        The Session generator calls this for a dequeued command that
        :meth:`discard_if_stale` kept. The stamp is the budget the caller has left
        minus :data:`EXPIRY_MARGIN_SECONDS`, so the Worker answers EXPIRED rather
        than run a command it reaches only after the API has stopped waiting
        (issue #3305). A command whose remaining budget is no more than the margin
        could not be answered in time, so it is dropped unsent like a stale one,
        and its pending entry goes with it. So is one whose remainder is under a
        nanosecond: it would encode as the zero Duration that means no expiry.
        A stop dropped here loses its record too, which the caller's timeout would
        otherwise keep for an answer that cannot come (issue #3736).
        A command with no deadline (a fire-and-forget one, or a final snapshot)
        is sent as it is, so a final snapshot's record is never dropped here,
        where nothing could answer it any more and the record would hold the
        server's stop convergence in flight for as long as the session lives
        (issue #3491).
        """

        command_id = msg.correlation_id
        entry = self._pending.get(command_id)
        if entry is None or entry[2] is None:
            return True
        loop_time = asyncio.get_running_loop().time()
        # Whole nanoseconds, rounded down so the stamp never outlasts the budget.
        # A Duration of zero is "no expiry" to the Worker, so a remainder too small
        # to encode as a positive Duration is dropped like any other too-late one.
        expires_after_ns = math.floor(
            (entry[2] - loop_time - EXPIRY_MARGIN_SECONDS) * 1_000_000_000
        )
        if expires_after_ns <= 0:
            del self._pending[command_id]
            self._stop_servers.pop(command_id, None)
            return False
        msg.api_command.expires_after.FromNanoseconds(expires_after_ns)
        return True

    def final_snapshot_outstanding(self, server_id: str) -> bool:
        """Whether a final snapshot of ``server_id`` still awaits its result.

        True while one is in flight for a waiting caller (``_snapshot_servers``)
        or was abandoned by its caller and may still report late
        (``_late_snapshots``). Both maps drop an entry exactly when no result can
        follow any more: the result arrived, the Worker's session ended or was
        superseded, or the command was dropped unsent as stale. A server's stop
        convergence counts as in flight while this holds (issue #3491), so one
        flow's release cannot land under another flow's unsettled upload. A late
        result's record waits in ``_clearing_snapshots`` while its release is
        written, and this does not read it: that snapshot has settled, and the
        release would otherwise refuse itself (issue #4023).
        """

        return any(
            sid == server_id
            for records in (self._snapshot_servers, self._late_snapshots)
            for _, sid, _ in records.values()
        )

    def outbound_for(self, worker_id: WorkerId) -> asyncio.Queue[pb.ApiMessage] | None:
        return self._outbound.get(worker_id)


def _to_api_command(command_id: str, server_id: str, command: Command) -> pb.ApiCommand:
    api = pb.ApiCommand(command_id=command_id, server_id=server_id)
    if isinstance(command, StartServerCommand):
        api.start.CopyFrom(
            pb.StartServer(
                driver=_DRIVER_TO_PROTO[command.driver],
                jar_relpath=command.jar_relpath,
                minecraft_version=command.minecraft_version,
                launch_mode=_LAUNCH_MODE_TO_PROTO[command.launch_mode],
                memory_limit_bytes=command.memory_limit_bytes,
                cpu_millis=command.cpu_millis,
                edits_before_launch=_edits(command.edits_before_launch),
                server_properties_seed=command.server_properties_seed,
            )
        )
    elif isinstance(command, StopServerCommand):
        api.stop.CopyFrom(pb.StopServer(force=command.force))
    elif isinstance(command, RestartServerCommand):
        api.restart.CopyFrom(
            pb.RestartServer(
                edits_before_launch=_edits(command.edits_before_launch),
                server_properties_seed=command.server_properties_seed,
            )
        )
    elif isinstance(command, ServerCommandCommand):
        api.server_command.CopyFrom(pb.ServerCommand(line=command.line))
    elif isinstance(command, HydrateCommand):
        api.hydrate.CopyFrom(
            pb.HydrateTrigger(
                transfer_url=command.transfer_url,
                transfer_token=command.transfer_token,
            )
        )
    elif isinstance(command, SnapshotCommand):
        api.snapshot.CopyFrom(
            pb.SnapshotTrigger(
                transfer_url=command.transfer_url,
                transfer_token=command.transfer_token,
                final=command.final,
            )
        )
    elif isinstance(command, ReadFileCommand):
        api.read_file.CopyFrom(pb.ReadFile(path=command.path))
    elif isinstance(command, EditFileCommand):
        api.edit_file.CopyFrom(pb.EditFile(path=command.path, content=command.content))
    elif isinstance(command, ListFilesCommand):
        api.list_files.CopyFrom(pb.ListFiles(path=command.path))
    elif isinstance(command, TunnelDialCommand):
        api.tunnel_dial.CopyFrom(
            pb.TunnelDial(
                server_id=server_id,
                endpoint=command.endpoint,
                token=command.token,
                tls_ca_pem=command.tls_ca_pem,
            )
        )
    elif isinstance(command, OpenBedrockTunnelCommand):
        api.open_bedrock_tunnel.CopyFrom(
            pb.OpenBedrockTunnel(
                server_id=server_id,
                relay_endpoint=command.relay_endpoint,
                bedrock_port=command.bedrock_port,
                token=command.token,
                tls_ca_pem=command.tls_ca_pem,
            )
        )
    elif isinstance(command, CloseBedrockTunnelCommand):
        api.close_bedrock_tunnel.CopyFrom(pb.CloseBedrockTunnel(server_id=server_id))
    elif isinstance(command, ReclaimDeletedServerCommand):
        api.reclaim_deleted_server.CopyFrom(pb.ReclaimDeletedServer())
    else:  # pragma: no cover - exhaustive over the Command union
        raise TypeError(f"unsupported command type: {type(command)!r}")
    return api


def _edits(edits: tuple[EditFileCommand, ...]) -> list[pb.EditFile]:
    return [pb.EditFile(path=e.path, content=e.content) for e in edits]


def _refuse_over_limit(msg: pb.ApiMessage) -> CommandResult | None:
    """The failure for a command too large to send, or ``None`` when it fits.

    A message over :data:`MAX_MESSAGE_BYTES` must never reach the stream: gRPC
    refuses it on either side's limit by ending the whole ``Session``, taking
    every server on that Worker with it (issue #3360). The command fails alone
    instead — a file command as the oversized-payload refusal the file cap itself
    produces (413 ``file_too_large`` at the edge), anything else as ``INTERNAL``.
    The WARN names the command and its server, never the payload.
    """

    size = msg.ByteSize()
    if size <= MAX_MESSAGE_BYTES:
        return None
    kind = msg.api_command.WhichOneof("command")
    _LOG.warning(
        "command exceeds the control-plane message limit; not sent",
        extra={
            "kind": kind,
            "server_id": msg.api_command.server_id,
            "command_id": msg.api_command.command_id,
            "size": size,
        },
    )
    message = f"command exceeds the {MAX_MESSAGE_BYTES}-byte control-plane limit"
    if kind in _FILE_COMMANDS:
        return CommandResult(
            code=CommandResultCode.FILE_ACCESS_DENIED,
            message=message,
            file_access_reason=FileAccessReason.PAYLOAD_TOO_LARGE,
        )
    return CommandResult(code=CommandResultCode.INTERNAL, message=message)


# How much of a Worker's error message a log line carries (issue #3363): the
# message can quote caller-controlled text and be as large as a control-plane
# message. The cap and marker are the ones the Worker's own WARN uses.
_MAX_LOGGED_ERROR_MESSAGE_CHARS = 1024


def _capped_for_log(message: str) -> str:
    if len(message) <= _MAX_LOGGED_ERROR_MESSAGE_CHARS:
        return message
    return message[:_MAX_LOGGED_ERROR_MESSAGE_CHARS] + "…[truncated]"


def _to_result(message: pb.CommandResult) -> CommandResult:
    if message.success:
        # command_output / file_content / file_listing share the result oneof;
        # the scalar arms read back as the proto default (empty) when unset, so
        # passing both is safe. file_listing is a message, so map it only when it
        # is the arm actually set.
        listing = None
        if message.WhichOneof("result") == "file_listing":
            listing = _to_listing(message.file_listing)
        # held_generation is read by PRESENCE, not value (issue #2481): the field
        # is proto3-optional precisely because generation 0 already means "held at
        # an unknown generation", so reading the scalar default would turn "the
        # Worker declared nothing" into "the Worker holds generation 0".
        held_generation = (
            message.held_generation if message.HasField("held_generation") else None
        )
        return CommandResult(
            code=CommandResultCode.OK,
            output=message.command_output,
            file_content=message.file_content,
            file_listing=listing,
            held_generation=held_generation,
        )
    code = _CODE_FROM_PROTO.get(message.error.code, CommandResultCode.INTERNAL)
    reason = _FILE_ACCESS_REASON_FROM_PROTO.get(
        message.error.file_access_reason, FileAccessReason.UNSPECIFIED
    )
    # By PRESENCE, as held_generation is (issue #4041): a proto3 bool reads False
    # when unset, and an older Worker never sets it, so the default would say its
    # hydrate left the working set as it was.
    swap_began = (
        message.error.swap_began if message.error.HasField("swap_began") else None
    )
    return CommandResult(
        code=code,
        message=message.error.message,
        file_access_reason=reason,
        swap_began=swap_began,
        transfer_failure_reason=_TRANSFER_FAILURE_REASON_FROM_PROTO.get(
            message.error.transfer_failure_reason, TransferFailureReason.UNSPECIFIED
        ),
    )


def _failure_detail(message: pb.CommandResult) -> str | None:
    """The reason a command failed, in the Worker's words; ``None`` on a success.

    The Worker's text when it sent any, else the error code — the same
    ``message or status.value`` fallback every other failed-command log in the API
    renders (``command_dispatch.py``, the final- and periodic-snapshot paths), so a
    failure always names something even from a Worker that sent no text (#2766).
    """

    if message.success:
        return None
    result = _to_result(message)
    return result.message or result.code.value


def _to_listing(message: pb.FileListing) -> FileListing:
    return FileListing(
        entries=tuple(
            FileEntry(
                name=e.name,
                kind=_FILE_ENTRY_KIND_FROM_PROTO.get(e.kind, FileEntryKind.OTHER),
                size=e.size,
            )
            for e in message.entries
        ),
        truncated=message.truncated,
    )


class GrpcControlPlane(ControlPlane):
    """:class:`ControlPlane` adapter over the shared :class:`ControlPlaneState`."""

    def __init__(
        self, state: ControlPlaneState, *, clock: Clock, timeout_seconds: float
    ) -> None:
        self._state = state
        self._clock = clock
        self._timeout = timeout_seconds
        self._background_tasks: set[asyncio.Task[None]] = set()

    def _now_timestamp(self) -> Timestamp:
        """Return a protobuf Timestamp from the injected clock."""
        ts = Timestamp()
        ts.FromDatetime(self._clock.now())
        return ts

    async def dispatch(
        self,
        *,
        worker_id: WorkerId,
        server_id: str,
        command: Command,
        timeout_override: float | None = None,
    ) -> CommandResult:
        queue = self._state.outbound_for(worker_id)
        if queue is None:
            raise WorkerNotConnectedError(worker_id.value)
        command_id = str(uuid.uuid4())
        api_command = _to_api_command(command_id, server_id, command)
        # A longer per-command budget (the start's hydrate phase, issue #822)
        # overrides the default command deadline for this one dispatch.
        timeout = self._timeout if timeout_override is None else timeout_override
        # A FINAL snapshot's server is recorded with the pending future so a timeout
        # or cancellation that discards the future still lets a late result — a
        # failure, canonically a TRANSFER_FAILED once the worker's transfer bound
        # aborts the upload (#874/#890) but potentially any failure, or a SUCCESS —
        # be matched to the held assignment (#891/#901). Only the stop-flow final
        # snapshot (``final``) is tracked: it is the sole command whose stop
        # wedges the row at (stopped, stopped, assigned) for the held-snapshot
        # window. Periodic and on-demand snapshots share the command type but take
        # no worker reservation (running-id snapshots are reservation-free), so a
        # stale late result of theirs must NOT clear a subsequent final-snapshot
        # hold — they are untracked.
        snapshot_server_id = (
            server_id
            if isinstance(command, SnapshotCommand) and command.final
            else None
        )
        # Every other command is sent with what is left of this budget as its
        # expiry (issue #3305, ``stamp_expiry``). A final snapshot never expires:
        # it is the stop's last capture and nothing retries it once it settles, so
        # it runs however late, and its late result releases the hold. The stamp
        # is not known yet, so the size gate counts the widest one the budget
        # allows, which ``stamp_expiry`` overwrites.
        expiry_budget = None if snapshot_server_id is not None else timeout
        if expiry_budget is not None:
            api_command.expires_after.CopyFrom(_widest_expiry(expiry_budget))
        msg = pb.ApiMessage(correlation_id=command_id, api_command=api_command)
        msg.sent_at.CopyFrom(self._now_timestamp())
        refusal = _refuse_over_limit(msg)
        if refusal is not None:
            return refusal
        # A stop's server is recorded the same way, so a late EXPIRED answer to
        # the stop is credited as its refusal (issue #3736).
        future = self._state.register_pending(
            command_id,
            worker_id,
            snapshot_server_id=snapshot_server_id,
            hold=command.hold if isinstance(command, SnapshotCommand) else None,
            stop_server_id=(
                server_id if isinstance(command, StopServerCommand) else None
            ),
            budget=expiry_budget,
        )
        await queue.put(msg)
        try:
            result, received_at = await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            self._state.discard_pending(command_id)
            raise CommandTimedOutError(command_id) from exc
        except WorkerNotConnectedError as exc:
            # The session ended with this command queued for it (a teardown or a
            # reconnect retired it): it may have reached the Worker and run, unlike
            # one dispatched to a Worker with no session (issue #3781).
            raise SessionEndedError(worker_id.value) from exc
        except asyncio.CancelledError:
            # A cancelled dispatch (the awaiting task was cancelled at this
            # await, e.g. the reconciler's at API shutdown during a stop's final
            # snapshot) abandons the future exactly like a timeout: the worker
            # keeps working and may report late. Discard the pending entry so a
            # final snapshot's record is promoted and its late result clears the
            # held assignment (issue #901) instead of being dropped on the
            # matched path — and so a cancelled future never lingers in _pending.
            # A client disconnect does not cancel an HTTP request's task here: on
            # the shipped uvicorn (h11) and Starlette ``BaseHTTPMiddleware``
            # stack, a disconnect reaches only a handler that reads the request
            # body (issue #3950).
            self._state.discard_pending(command_id)
            raise
        return dataclasses.replace(_to_result(result), answered_at=received_at)

    async def dispatch_fire_and_forget(
        self, *, worker_id: WorkerId, server_id: str, command: Command
    ) -> None:
        """Send ``command`` without awaiting its ``CommandResult`` (RELAY.md 4).

        The relay's TUNNEL decision dispatches a ``TunnelDial`` as a side effect:
        the Worker's real "result" is the dial-back arriving at the relay, so the
        ResolveJoin response must return immediately rather than blocking on the
        ``CommandResult``. The result is still correlated and logged for
        diagnostics by a detached task, which also discards the pending entry on
        timeout or cancellation (#1791) so the correlation map stays bounded.

        Raises :class:`WorkerNotConnectedError` synchronously when the Worker has
        no live session — the caller maps that to a STOPPED decision.
        """

        queue = self._state.outbound_for(worker_id)
        if queue is None:
            raise WorkerNotConnectedError(worker_id.value)
        command_id = str(uuid.uuid4())
        api_command = _to_api_command(command_id, server_id, command)
        msg = pb.ApiMessage(correlation_id=command_id, api_command=api_command)
        msg.sent_at.CopyFrom(self._now_timestamp())
        if _refuse_over_limit(msg) is not None:
            return
        future = self._state.register_pending(command_id, worker_id)
        await queue.put(msg)
        # Fire-and-forget: the result is not awaited here. The task is held in
        # _background_tasks so it is not GC-collected mid-flight; a done callback
        # removes it once the coroutine finishes.
        task = asyncio.create_task(
            self._log_fire_and_forget_result(command_id, server_id, future)
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _log_fire_and_forget_result(
        self,
        command_id: str,
        server_id: str,
        future: asyncio.Future[_Answer],
    ) -> None:
        try:
            result, _ = await asyncio.wait_for(future, timeout=self._timeout)
        except (TimeoutError, WorkerNotConnectedError):
            # The dial-back never arriving is a relay-side timeout (RELAY.md
            # Section 10), recovered there; the API only notes the missing result.
            self._state.discard_pending(command_id)
            _LOG.info(
                "no CommandResult for fire-and-forget command",
                extra={"command_id": command_id, "server_id": server_id},
            )
            return
        except asyncio.CancelledError:
            # The logger task was cancelled at this await (process shutdown, or
            # GC of an abandoned task). Discard the entry so the correlation map
            # stays bounded, mirroring dispatch's cancellation arm (issue #1791).
            self._state.discard_pending(command_id)
            raise
        if result.success:
            _LOG.debug(
                "fire-and-forget command acknowledged",
                extra={"command_id": command_id, "server_id": server_id},
            )
        else:
            _LOG.warning(
                "fire-and-forget command failed",
                extra={
                    "command_id": command_id,
                    "server_id": server_id,
                    "error": _capped_for_log(result.error.message),
                },
            )
