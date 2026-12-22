"""The control-plane gRPC server: hosts ``WorkerService.Session`` (Section 5.1).

This is the edge adapter for the API↔Worker control plane. It implements the
single bidirectional RPC and enforces the stream lifecycle from
CONTROL_PLANE.md Section 4:

1. **Authenticate** the stream from a shared credential carried in call
   metadata (``authorization: Bearer <credential>``, NFR-SEC-1). A missing or
   wrong credential aborts the stream with ``UNAUTHENTICATED`` before any
   message is processed.
2. **Register first.** The first ``WorkerMessage`` MUST carry ``Register``
   (FR-WRK-1); anything else aborts with ``FAILED_PRECONDITION``. The wait for
   it is bounded (issue #1700): a client that connects and sends nothing is
   aborted with ``DEADLINE_EXCEEDED``. On success the Worker is added to the
   :class:`WorkerRegistry` and the API replies
   ``RegisterAck{heartbeat_interval}``.
3. **Steady state.** ``Event{Heartbeat}`` refreshes liveness (FR-WRK-2);
   ``Event{StatusChange}`` reconciles the server's observed state through the
   :class:`ServerStateSink` (FR-SRV-4); ``CommandResult`` resolves the pending
   correlation so a dispatched command's awaiter unblocks (CONTROL_PLANE.md
   Sections 3, 5). ``LogLine`` / ``Metrics`` are relayed to subscribed clients
   through the :class:`RealTimeEvents` Port (FR-MON-2..3); the publish is
   non-blocking, so a slow subscriber never back-pressures the stream. An
   applied ``StatusChange`` is relayed on the same bus by the sink, after its
   commit (FR-MON-1).
   The API may also push ``ApiCommand`` messages on this stream: they ride the
   Worker's outbound queue, drained by the ``Session`` generator.
4. **Disconnect.** When the stream ends (clean close or transport error) the
   Worker is marked offline and its servers' observed state set to ``unknown``
   (FR-WRK-4).

Only this module (and the wiring layer) touches grpcio; the domain and
application layers stay transport-free (ARCHITECTURE.md Section 2.1). The
generated stubs are excluded from strict typing (pyproject ``[tool.mypy]``), so
the few interactions with them are annotated pragmatically.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
from collections.abc import AsyncIterator
from typing import Any

import grpc
from grpc import aio

from mc_server_dashboard_api.core.adapters.database import (
    is_database_timeout,
    is_transient_database_error,
)
from mc_server_dashboard_api.core.domain.health import DatabasePing
from mc_server_dashboard_api.fleet.adapters.control_plane import (
    MAX_MESSAGE_BYTES,
    ControlPlaneState,
)
from mc_server_dashboard_api.fleet.adapters.credential import credential_matches
from mc_server_dashboard_api.fleet.domain.clock import Clock
from mc_server_dashboard_api.fleet.domain.control_plane import WorkerNotConnectedError
from mc_server_dashboard_api.fleet.domain.entities import Worker, WorkerStatus
from mc_server_dashboard_api.fleet.domain.errors import InvalidWorkerIdError
from mc_server_dashboard_api.fleet.domain.real_time_events import (
    EventStream,
    RealTimeEvent,
    RealTimeEvents,
)
from mc_server_dashboard_api.fleet.domain.registry import SessionToken, WorkerRegistry
from mc_server_dashboard_api.fleet.domain.server_state_sink import ServerStateSink
from mc_server_dashboard_api.fleet.domain.value_objects import (
    DriverKind,
    HostResources,
    WorkerCapabilities,
    WorkerId,
)
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from mcsd.controlplane.v1.control_plane_pb2_grpc import (
    WorkerServiceServicer,
    add_WorkerServiceServicer_to_server,
)

_LOG = logging.getLogger(__name__)

# Map the wire observed-state enum onto the sink's state string (CONTROL_PLANE.md
# Section 6). Every documented state has an entry, including SERVER_STATE_UNKNOWN
# (issue #2474) — a Worker that cannot confirm an instance's fate asserts unknown
# rather than guessing, and dropping that report would leave the row asserting a
# staler state as fact. UNSPECIFIED alone has no mapping and is dropped: it is the
# proto zero value, never something a well-behaved Worker sends deliberately.
_STATE_BY_PROTO: dict[int, str] = {
    pb.SERVER_STATE_STARTING: "starting",
    pb.SERVER_STATE_RUNNING: "running",
    pb.SERVER_STATE_STOPPING: "stopping",
    pb.SERVER_STATE_STOPPED: "stopped",
    pb.SERVER_STATE_RESTARTING: "restarting",
    pb.SERVER_STATE_CRASHED: "crashed",
    pb.SERVER_STATE_UNKNOWN: "unknown",
}

# Map the wire crash reason onto the name the status frame carries (CONTROL_PLANE.md
# Section 6, issue #1093). UNSPECIFIED — an unclassified crash, any other state, or
# a value from a newer Worker this API does not know — is the empty string.
_CRASH_REASON_BY_PROTO: dict[int, str] = {
    pb.CRASH_REASON_FORGE_INSTALL_FAILED: "forge_install_failed",
    pb.CRASH_REASON_FORGE_INSTALL_OUT_OF_MEMORY: "forge_install_out_of_memory",
    pb.CRASH_REASON_FORGE_INSTALL_JAVA_INCOMPATIBLE: (
        "forge_install_java_incompatible"
    ),
    pb.CRASH_REASON_JAVA_INCOMPATIBLE: "java_incompatible",
    pb.CRASH_REASON_OUT_OF_MEMORY: "out_of_memory",
}

# Metadata key carrying the shared Worker credential (NFR-SEC-1). gRPC lowercases
# metadata keys; the value is "Bearer <credential>" by convention.
_AUTH_METADATA_KEY = "authorization"
_BEARER_PREFIX = "Bearer "

# The API advertises a heartbeat interval a few times tighter than its liveness
# timeout so a Worker normally beats several times before the window lapses
# (CONTROL_PLANE.md Section 4.3).
_HEARTBEAT_INTERVAL_DIVISOR = 3

# Cap on consecutive per-message handler failures before the session is treated
# as terminal (issue #807). The per-message log-and-continue (issue #776)
# contains a single bad event, but an unbounded skip keeps the session alive
# against a permanently poisoned sink: every StatusChange is discarded while the
# worker stays "online". After this many consecutive failures, letting the next
# one propagate ends the session, which marks the worker disconnected. The
# counter resets on any successful handle. A database outage is not such a
# failure: its message is held and retried instead (issue #3614), since ending
# the session would only lose the report.
_MAX_CONSECUTIVE_HANDLER_FAILURES = 5

# Backoff between the retries of a message held through a database outage
# (issue #3614): it doubles from the first value up to the cap. The hold itself
# has no time budget; it ends when the message is applied or the session ends.
_HOLD_RETRY_INITIAL_SECONDS = 0.5
_HOLD_RETRY_MAX_SECONDS = 10.0

# The least time between two WARNINGs of one hold (issue #4216). Past the one at
# its start, a hold whose retries keep failing says so again once this has
# passed, so the logs show a Worker's reports stuck for minutes.
_HOLD_WARNING_INTERVAL = dt.timedelta(minutes=1)

# How long a message's first attempt may run before its hold starts (issue
# #4042). A database that stopped answering fails a statement only at the
# driver's bound, ``database.statement_timeout_seconds``, while a busy log stream
# fills the queue within about a second; the reader then stops, and the session
# ends 10 s later when the Worker's send stalls, or once the heartbeats lapse. So
# the hold, and its purge of the queue, starts at this deadline, under a third of
# the Worker's limit, while the attempt goes on: cancelling it could abandon a
# commit that still lands, which the retry would then apply a second time (review
# r1 of #4049). The driver's bounds end the attempt.
_FIRST_ATTEMPT_TIMEOUT_SECONDS = 3.0

# How long a registration's database work may run before its RegisterAck: the
# assignment rebuild, the repeat of the previous session's mark-unknown (issue
# #3745) and the held-server lookup, together (issue #4050). The driver's
# statement bound is past the Worker's 30 s wait for the ack, after which it
# re-registers and starts the same stalled work again. So the work is cancelled at
# this deadline, a third of that wait: a rebuild or a repeated mark ends the
# registration with UNAVAILABLE, which the Worker retries with backoff, and a
# lookup sends the ack with no ids, as on any of its failures. The reads abandon
# no write when cancelled. The repeated mark may: a commit already sent may still
# land, its status frames unpublished, and its stamp is earlier than every report
# of a later session, so it overwrites none. A statement cancelled on a stalled
# connection returns once SQLAlchemy has given that connection 2 s to close, so
# the answer leaves within 12 s. The teardown of a refused registration bounds its
# mark-unknown write by the same value (issue #4091). That cancel abandons a
# write the same way, and the teardown logs it as abandoned.
_REGISTRATION_DATABASE_TIMEOUT_SECONDS = 10.0

# Backpressure limit on the queue between the inbound reader task and the
# processor task (issue #1698). Heartbeats bypass this queue entirely. Every
# other message is queued in arrival order: StatusChange and CommandResult,
# which are DB-bound, and log lines and metrics, which are only relayed but
# keep their place relative to status frames. While a message is held
# through a database outage, the log lines and metrics read are dropped
# instead, and those already queued are purged as the hold starts (issue
# #4028). A bounded queue keeps a burst from consuming unbounded memory; the
# size is generous enough that a healthy processor never blocks the reader.
_INBOUND_QUEUE_MAXSIZE = 1024

# A queued message, with the instant the reader read it (issue #4118).
_Received = tuple[pb.WorkerMessage, dt.datetime]

_DRIVER_BY_KIND: dict[int, DriverKind] = {
    pb.EXECUTION_DRIVER_KIND_CONTAINER: DriverKind.CONTAINER,
}

# Map the wire log-stream enum onto the relayed payload string (FR-MON-2). An
# unspecified value is relayed as "stdout" — the conservative default.
_LOG_STREAM_BY_PROTO: dict[int, str] = {
    pb.LOG_STREAM_STDOUT: "stdout",
    pb.LOG_STREAM_STDERR: "stderr",
}

# Bound on the wait for the first (Register) message after the stream opens
# (issue #1700). A healthy Worker sends Register immediately on connect, so a
# credentialed client that connects and then sends nothing is broken or hostile;
# without a deadline each such connect parks a servicer coroutine forever (the
# liveness watchdog is only armed after registration, and gRPC keepalive detects
# only a dead transport, not an idle-but-ACKing peer). Expiry aborts the stream
# with DEADLINE_EXCEEDED. Generous relative to a healthy connect (milliseconds)
# so a slow link never trips it.
_REGISTRATION_TIMEOUT_SECONDS = 10.0

# Server-side gRPC keepalive: transport-level dead-peer detection. The server
# sends HTTP/2 PINGs at heartbeat_timeout intervals; if the peer does not ACK
# within _KEEPALIVE_TIMEOUT_MS, the transport closes and the Session teardown
# fires mark_worker_servers_unknown (issue #1600).
_KEEPALIVE_TIMEOUT_MS = 20_000

# Shutdown budget for the Session teardowns (issue #3555): the wait for every
# handler to reach its teardown and for those teardowns to finish. A normal
# mark-unknown write takes milliseconds, so this is still wide headroom; past it
# the drain cancels what is left. The engine's statement bound,
# ``database.statement_timeout_seconds``, is far longer, so without this a held
# row lock would block shutdown for minutes. It is this short so that the API's
# shutdown fits Docker's 10 s stop default, since the api service has no
# stop_grace_period (issue #4185): this 1 s and the settle's 2 s follow up to 5 s
# for a backup the schedule drain cancels, which leaves 2 s for uvicorn's own
# steps and a margin (CONFIGURATION.md Section 5.14).
_TEARDOWN_DRAIN_SECONDS = 1.0

# Bound on the wait for cancelled teardowns to settle once the budget is spent,
# in case a DB driver does not honour the cancel promptly. A statement cancelled
# on a stalled connection returns once SQLAlchemy has given that connection 2 s
# to close, so a shorter settle would give up on a teardown still closing it.
_TEARDOWN_SETTLE_SECONDS = 2.0

# Floor on how often the server accepts client keepalive PINGs. The Worker
# dials with client-side keepalive (Time=20s, worker/cmd/worker/main.go, issue
# #1709), and C-core's default ping-strike enforcement (min interval 5 min,
# max 2 strikes) would answer that cadence with GOAWAY ENHANCE_YOUR_CALM,
# because the API->Worker direction is mostly idle so the pings arrive
# "without data". Half the Worker's cadence leaves margin for timing skew.
_MIN_PING_INTERVAL_MS = 10_000


def _keepalive_options(heartbeat_timeout: dt.timedelta) -> list[tuple[str, int]]:
    """Derive server-side gRPC keepalive channel options from heartbeat_timeout."""

    return [
        ("grpc.keepalive_time_ms", int(heartbeat_timeout.total_seconds() * 1000)),
        ("grpc.keepalive_timeout_ms", _KEEPALIVE_TIMEOUT_MS),
        # Required: the default of 2 stops PINGs after 2 pings with no outbound
        # data, and the API->Worker direction is mostly idle.
        ("grpc.http2.max_pings_without_data", 0),
        # Permit the Worker's client-side keepalive (issue #1709; see
        # _MIN_PING_INTERVAL_MS). permit_without_calls covers the Worker's
        # PermitWithoutStream pings between Session streams (reconnect backoff).
        ("grpc.http2.min_ping_interval_without_data_ms", _MIN_PING_INTERVAL_MS),
        ("grpc.keepalive_permit_without_calls", 1),
    ]


def _server_options(heartbeat_timeout: dt.timedelta) -> list[tuple[str, int]]:
    """The control-plane server's channel options: keepalive and message size.

    The size limit is :data:`MAX_MESSAGE_BYTES` in both directions. gRPC's
    defaults are 4 MiB to receive — a ReadFile result of 4 MiB of file plus its
    envelope did not fit, and refusing it ended the whole Session — and
    unlimited to send, which left the Worker's receive limit as the only bound
    (issue #3360).
    """

    return [
        *_keepalive_options(heartbeat_timeout),
        ("grpc.max_receive_message_length", MAX_MESSAGE_BYTES),
        ("grpc.max_send_message_length", MAX_MESSAGE_BYTES),
    ]


def _emitted_at_from_proto(message: pb.WorkerMessage) -> dt.datetime | None:
    """Return the Worker's authoritative event time, or None when unset/zero.

    A WorkerMessage omits ``emitted_at`` (or leaves it at the zero Timestamp)
    when the Worker does not stamp it; the relay then falls back to receive
    time downstream, so this returns None for both cases. The returned datetime
    is timezone-aware (UTC), matching the proto Timestamp contract.
    """

    if not message.HasField("emitted_at"):
        return None
    emitted = message.emitted_at.ToDatetime(tzinfo=dt.timezone.utc)
    if emitted == dt.datetime.fromtimestamp(0, tz=dt.timezone.utc):
        return None
    return emitted


def _capabilities_from_proto(caps: pb.WorkerCapabilities) -> WorkerCapabilities:
    drivers = {
        _DRIVER_BY_KIND[kind] for kind in caps.drivers if kind in _DRIVER_BY_KIND
    }
    resources = HostResources(
        cpu_cores=caps.resources.cpu_cores,
        memory_bytes=caps.resources.memory_bytes,
    )
    return WorkerCapabilities(
        drivers=frozenset(drivers),
        max_servers=caps.max_servers,
        resources=resources,
    )


def _is_heartbeat(message: pb.WorkerMessage) -> bool:
    """True when the message is a pure heartbeat event (no DB work needed)."""

    return (
        message.WhichOneof("payload") == "event"
        and message.event.WhichOneof("event") == "heartbeat"
    )


class _Hold:
    """Whether a session's processor holds a message, shared with its reader.

    While :attr:`active`, the reader drops the log lines and metrics it reads
    rather than queueing them behind the held message, so a busy log stream
    cannot fill the queue and stop the heartbeats being read (issue #4028).
    :meth:`start` also purges the ones queued while the message's first attempt
    was still failing, which frees a reader the full queue stopped. Dropping
    repositions nothing, so the frames still relayed keep their order relative
    to status frames.
    """

    def __init__(self, queue: asyncio.Queue[_Received | None]) -> None:
        self._queue = queue
        self.active = False
        self.started_at: dt.datetime | None = None
        self.logs = 0
        self.metrics = 0

    def start(self, now: dt.datetime) -> None:
        """Start dropping, and purge the log lines and metrics already queued.

        ``now`` is when the hold starts, which its age counts from. The queue is
        emptied and refilled with what is kept, in order, with no await in
        between, so nothing else can reach it meanwhile.
        """

        self.active = True
        self.started_at = now
        kept = []
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item is None or not self.drop(item[0]):
                kept.append(item)
        for item in kept:
            self._queue.put_nowait(item)

    def drop(self, message: pb.WorkerMessage) -> bool:
        """Count ``message`` and return True if it is dropped during a hold."""

        if not self.active or message.WhichOneof("payload") != "event":
            return False
        event = message.event.WhichOneof("event")
        if event == "log_line":
            self.logs += 1
        elif event == "metrics":
            self.metrics += 1
        else:
            return False
        return True


class WorkerSessionServicer(WorkerServiceServicer):
    """Servicer enforcing the control-plane stream lifecycle (Section 4)."""

    def __init__(
        self,
        *,
        registry: WorkerRegistry,
        clock: Clock,
        worker_credential: str,
        heartbeat_timeout: dt.timedelta,
        transfer_deadline: dt.timedelta,
        control_plane: ControlPlaneState,
        state_sink: ServerStateSink,
        real_time_events: RealTimeEvents,
        database_ping: DatabasePing,
    ) -> None:
        self._registry = registry
        self._clock = clock
        self._credential = worker_credential
        self._heartbeat_interval = heartbeat_timeout / _HEARTBEAT_INTERVAL_DIVISOR
        # Worker-side bound for one data-plane transfer (issue #874). It is the
        # API's hydrate/snapshot budget plus a margin, so it is always >= the API
        # budget: the API-side dispatch timeout fires first, this is the cleanup
        # backstop. Advertised in RegisterAck so the Worker derives it from one
        # source (mirrors heartbeat_interval).
        self._transfer_deadline = transfer_deadline
        self._control_plane = control_plane
        self._state_sink = state_sink
        self._real_time_events = real_time_events
        self._database_ping = database_ping
        # Session teardowns still in flight, by worker, held so a teardown that
        # outlives its cancelled RPC task is neither garbage-collected nor cut
        # off at shutdown (issue #3555, :meth:`drain_teardowns`).
        self._teardowns: dict[asyncio.Future[None], WorkerId] = {}
        # Session handlers that have not yet handed off their teardown. Stopping
        # the gRPC server cancels them but does not wait for them, so the drain
        # waits for this set to empty before it looks at ``_teardowns``.
        self._handlers: set[asyncio.Future[object]] = set()
        self._handlers_idle = asyncio.Event()
        self._handlers_idle.set()
        # Set whenever a handler leaves, so the drain's settle phase wakes for
        # each late hand-off rather than only once every handler is gone.
        self._handler_left = asyncio.Event()

    async def drain_teardowns(self) -> None:
        """Finish every Session teardown, within one budget (issue #3555).

        The app calls this after the gRPC server stops and before it disposes
        the engine the teardowns write through. It waits for each handler to
        hand off its teardown, then for the teardowns to finish. Past
        :data:`_TEARDOWN_DRAIN_SECONDS` it logs the workers left and settles
        for up to :data:`_TEARDOWN_SETTLE_SECONDS`: it cancels every teardown,
        including one a still-unwinding handler hands off meanwhile, until no
        handler or teardown is left. gRPC owns the handler tasks, and the stop
        has already cancelled them, so only their teardowns are cancelled here.
        """

        try:
            async with asyncio.timeout(_TEARDOWN_DRAIN_SECONDS):
                await self._handlers_idle.wait()
                while self._teardowns:
                    await asyncio.wait(set(self._teardowns))
            return
        except TimeoutError:
            pass
        _LOG.error(
            "session teardowns did not finish within %.1fs; cancelling them "
            "(workers: %s; %d handlers had not reached teardown)",
            _TEARDOWN_DRAIN_SECONDS,
            sorted(worker.value for worker in self._teardowns.values()),
            len(self._handlers),
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TEARDOWN_SETTLE_SECONDS
        cancelled: set[asyncio.Future[None]] = set()
        while self._handlers or self._teardowns:
            for task in self._teardowns.keys() - cancelled:
                task.cancel()
                cancelled.add(task)
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            self._handler_left.clear()
            handler_left = asyncio.ensure_future(self._handler_left.wait())
            waiters: set[asyncio.Future[Any]] = {*self._teardowns, handler_left}
            try:
                await asyncio.wait(
                    waiters,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                handler_left.cancel()
        if self._handlers or self._teardowns:
            _LOG.error(
                "session teardowns did not settle within %.1fs of their cancel; "
                "shutting down without them (workers: %s; %d handlers never "
                "handed off)",
                _TEARDOWN_SETTLE_SECONDS,
                sorted(worker.value for worker in self._teardowns.values()),
                len(self._handlers),
            )

    def _enter_handler(self) -> asyncio.Future[object]:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        self._handlers_idle.clear()
        # An exit before the teardown hand-off (an abort, a cancel during
        # registration) ends the RPC task, which leaves the set here.
        task.add_done_callback(self._leave_handler)
        return task

    def _leave_handler(self, task: asyncio.Future[object]) -> None:
        self._handlers.discard(task)
        self._handler_left.set()
        if not self._handlers:
            self._handlers_idle.set()

    async def _watch_liveness(self, worker_id: WorkerId, session: SessionToken) -> None:
        """Poll worker liveness and return when heartbeats lapse (issue #1600).

        The registry derives liveness from ``Clock.now()`` vs
        ``last_heartbeat_at``; polling at ``heartbeat_interval`` (timeout/3)
        gives prompt detection while keeping the check cheap. Returning ends
        the ``Session`` generator's ``asyncio.wait``, triggering the existing
        teardown path (``mark_disconnected`` + ``mark_worker_servers_unknown``).
        """

        interval = self._heartbeat_interval.total_seconds()
        while True:
            await asyncio.sleep(interval)
            if not self._registry.is_current_session(worker_id, session):
                return  # superseded by reconnect
            snapshot = self._registry.get(worker_id)
            if snapshot is None or snapshot.status is WorkerStatus.OFFLINE:
                _LOG.warning(
                    "worker heartbeat lapsed; ending session",
                    extra={"worker_id": worker_id.value},
                )
                return

    async def Session(  # noqa: N802 (gRPC-generated method name)
        self,
        request_iterator: AsyncIterator[pb.WorkerMessage],
        context: aio.ServicerContext,
    ) -> AsyncIterator[pb.ApiMessage]:
        handler = self._enter_handler()
        await self._authenticate(context)

        (
            worker_id,
            correlation_id,
            session,
            checked_ids,
            torn_ids,
            previous_end,
        ) = await self._register(request_iterator, context)
        # Tracks the in-flight outbound.get() so the finally can cancel it even if
        # this generator is cancelled mid-await (an abrupt gRPC RPC cancel): an
        # uncancelled get() would await the orphaned queue forever, leaking a
        # Task+Queue per disconnect (issue #788).
        outbound_get: asyncio.Future[pb.ApiMessage] | None = None
        outbound: asyncio.Queue[pb.ApiMessage] | None = None
        reader: asyncio.Future[None] | None = None
        watchdog: asyncio.Future[None] | None = None
        refused = False
        # The teardown owns everything from the registry write on (issue #3555):
        # a cancel or abort before the stream is serving (during the rebuild or
        # the held-server lookup below) must still offline the Worker and mark
        # its servers unknown, under the same session guards.
        try:
            # The registry resets this Worker's load to zero on (re)registration;
            # rebuild it from the authoritative running-server tally so placement is
            # correct after a reconnect (epic #7 reconciliation obligation). Until
            # the rebuild lands, the Worker is no placement candidate (#4799).
            deadline = (
                asyncio.get_running_loop().time()
                + _REGISTRATION_DATABASE_TIMEOUT_SECONDS
            )
            try:
                async with asyncio.timeout_at(deadline):
                    await self._rebuild_assignments(worker_id, session)
                    # Repeat the previous session's teardown write, which may
                    # have failed (issue #3745), or which a session this
                    # registration superseded never makes (issue #4463): the
                    # resync after the ack reports only the servers the Worker
                    # still holds, so a server it forgot meanwhile would keep
                    # its last report. Stamped with that session's end, the
                    # write is earlier than every report of this session or a
                    # newer one, so it needs no session guard, and it selects
                    # no server that the teardown's write, if it landed,
                    # already marked.
                    if previous_end is not None:
                        await self._state_sink.mark_worker_servers_unknown(
                            worker_id=worker_id.value, observed_at=previous_end
                        )
                    # Hold each server whose set the Worker reports torn (issue
                    # #3204) before the session opens. The Worker is a placement
                    # candidate from the rebuild above (issue #4799), but no
                    # command is sent on this session until ``open_session``
                    # below, so the mark is written before this session can
                    # carry a start. A write that fails refuses the
                    # registration, which the Worker retries.
                    if torn_ids:
                        await self._state_sink.mark_torn_working_sets(
                            worker_id=worker_id.value, server_ids=torn_ids
                        )
            except TimeoutError:
                _LOG.warning(
                    "the database did not answer the registration's database "
                    "work within %.1fs; refusing the registration",
                    _REGISTRATION_DATABASE_TIMEOUT_SECONDS,
                    extra={"worker_id": worker_id.value},
                )
                self._registry.mark_disconnected(worker_id, session)
                refused = True
                await context.abort(
                    grpc.StatusCode.UNAVAILABLE,
                    "the database did not answer the registration in time",
                )
            except Exception:
                _LOG.warning(
                    "the registration's database work failed; tearing down "
                    "registration",
                    extra={"worker_id": worker_id.value},
                    exc_info=True,
                )
                self._registry.mark_disconnected(worker_id, session)
                refused = True
                await context.abort(
                    grpc.StatusCode.UNAVAILABLE,
                    "assignment rebuild failed during registration",
                )

            # Race-free under cooperative scheduling (no await between this check
            # and open_session): a stale session that lost the registry to a newer
            # reconnect during its DB awaits is aborted before it can overwrite the
            # current session's outbound queue (issue #1694).
            if not self._registry.is_current_session(worker_id, session):
                await context.abort(
                    grpc.StatusCode.ABORTED,
                    "registration superseded by a newer session",
                )
            outbound = self._control_plane.open_session(worker_id, session)
            # Read inbound events/results in a background task while this generator
            # yields the Worker's outbound commands; both share the one stream.
            reader = asyncio.ensure_future(
                self._read_inbound(worker_id, session, request_iterator)
            )
            # Application-level heartbeat watchdog (issue #1600): polls the
            # registry's derived liveness at heartbeat_interval; returns when
            # heartbeats lapse, ending the Session through the normal teardown.
            watchdog = asyncio.ensure_future(self._watch_liveness(worker_id, session))
            # Compute which servers the Worker listed no longer exist: the held ones
            # (issue #924) and the ones whose scratch dir holds no working set
            # (issue #3794). Fail-safe: any exception returns an empty list so a DB
            # error never misclassifies a live server as deleted, and so does the
            # registration's deadline running out (issue #4050). The lookup runs
            # with the session already open (issue #3679): a delete that commits
            # after the lookup read its server is reported to every connected
            # Worker, and that report lands on this session's queue, behind the ack,
            # instead of finding no session and being lost until the next
            # registration.
            unknown_held_ids: list[str] = []
            if checked_ids:
                try:
                    async with asyncio.timeout_at(deadline):
                        existing = await self._state_sink.existing_server_ids(
                            server_ids=checked_ids
                        )
                    unknown_held_ids = [
                        sid for sid in checked_ids if sid not in existing
                    ]
                except Exception:
                    _LOG.warning(
                        "failed to compute unknown held servers; sending empty list",
                        extra={"worker_id": worker_id.value},
                        exc_info=True,
                    )
            yield self._register_ack(
                correlation_id=correlation_id,
                unknown_held_server_ids=unknown_held_ids,
            )
            while True:
                outbound_get = asyncio.ensure_future(outbound.get())
                done, _ = await asyncio.wait(
                    {outbound_get, reader, watchdog},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if outbound_get in done:
                    msg = outbound_get.result()
                    # A command is stamped with its expiry here, as it is sent
                    # (issue #3305); one with no budget left is dropped as stale.
                    if msg.WhichOneof("payload") == "api_command" and (
                        self._control_plane.discard_if_stale(msg.correlation_id)
                        or not self._control_plane.stamp_expiry(msg)
                    ):
                        _LOG.info(
                            "dropping stale queued command",
                            extra={
                                "worker_id": worker_id.value,
                                "command_id": msg.correlation_id,
                            },
                        )
                        continue
                    yield msg
                else:
                    # The inbound stream ended or the watchdog detected a
                    # heartbeat lapse; stop yielding and tear down.
                    outbound_get.cancel()
                    break
        finally:
            if outbound_get is not None:
                outbound_get.cancel()
            if reader is not None:
                reader.cancel()
            if watchdog is not None:
                watchdog.cancel()
            # The rest of the teardown runs in a task this servicer owns, shielded
            # from the RPC task (issue #3555). gRPC cancels the RPC task when the
            # peer's transport dies, and that cancel can land after the inbound
            # EOF has already started this teardown; awaited here, it would cut
            # the mark-unknown write and the log line, with only a DEBUG trace.
            teardown = asyncio.ensure_future(
                self._teardown(
                    worker_id, session, outbound, reader, watchdog, refused=refused
                )
            )
            self._teardowns[teardown] = worker_id
            teardown.add_done_callback(self._forget_teardown)
            self._leave_handler(handler)
            await asyncio.shield(teardown)

    def _forget_teardown(self, teardown: asyncio.Future[None]) -> None:
        self._teardowns.pop(teardown, None)

    async def _teardown(
        self,
        worker_id: WorkerId,
        session: SessionToken,
        outbound: asyncio.Queue[pb.ApiMessage] | None,
        reader: asyncio.Future[None] | None,
        watchdog: asyncio.Future[None] | None,
        *,
        refused: bool,
    ) -> None:
        """Finish a Session whose stream ended (FR-WRK-4, CONTROL_PLANE.md 4.4).

        ``outbound``, ``reader`` and ``watchdog`` are ``None`` when the Session
        ended after registering but before it opened them. ``refused`` is set
        when the Session ended because its registration was refused with
        ``UNAVAILABLE``.
        """

        # Retrieve the reader's outcome so a transport error it raised is not
        # logged as an unretrieved task exception; a cancellation is expected.
        # A genuine terminal error (e.g. a transport drop, or an unexpected
        # error escaping the handler) is logged at warning with the worker id
        # so the cause is not silently lost (issue #776).
        if reader is not None:
            try:
                await reader
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOG.warning(
                    "worker session reader ended with an error",
                    extra={"worker_id": worker_id.value},
                    exc_info=True,
                )
        if watchdog is not None:
            try:
                await watchdog
            except asyncio.CancelledError:
                pass
            except Exception:
                _LOG.warning(
                    "watchdog raised unexpectedly",
                    extra={"worker_id": worker_id.value},
                    exc_info=True,
                )
        # Fail this worker's in-flight commands immediately: its outbound
        # stream is gone, so they can never be answered. Awaiters get a typed
        # WorkerNotConnectedError now instead of riding the full timeout.
        # Guarded by this Session's token so a stale teardown after a
        # reconnect does not fail the NEW session's in-flight futures
        # (CONTROL_PLANE.md Section 4.4). Runs before close_session, which
        # drops this worker's session record.
        self._control_plane.fail_worker_pending(
            worker_id, session, WorkerNotConnectedError(worker_id.value)
        )
        if outbound is not None:
            self._control_plane.close_session(worker_id, outbound)
        # Pass this Session's token so a delayed teardown only offlines the
        # Worker if it has not reconnected on a newer Session (Section 4.4).
        self._registry.mark_disconnected(worker_id, session)
        # Guard the bulk observed=unknown write with this Session's token too,
        # so a stale teardown after a reconnect does not write at all (issue
        # #775, CONTROL_PLANE.md 4.4). A reconnect can still come after the
        # check, while the write waits on the database, and its reports can
        # commit first (issue #4092). The sink stamps the write before its first
        # await, with no await between the check and the call, so those
        # reports are stamped later, and the write leaves every server observed
        # later than its stamp. The reader has finished above, so this
        # session's own reports are all stamped earlier and still marked.
        if self._registry.is_current_session(worker_id, session):
            # After a refused registration the write is bounded as the
            # registration's database work is (issue #4091). That Worker is
            # alive and retries, and each refusal's write would otherwise hold a
            # pool connection for the driver's bounds while the database stalls.
            # Its session carried no reports, and its next registration repeats
            # the write (issue #3745), so a write past the bound is abandoned.
            # Any other ending keeps its write unbounded: that Worker may never
            # come back, and its servers would keep reading as last reported.
            # Entering the bound does not suspend, so the write is still entered
            # with no await after the check.
            # Logged here rather than raised: once the RPC's cancel has broken
            # the shield, nothing awaits this task's outcome. Only the bound
            # running out is the skip; a TimeoutError the write raised itself is
            # a failure like any other (issue #4216).
            bound = asyncio.timeout(
                _REGISTRATION_DATABASE_TIMEOUT_SECONDS if refused else None
            )
            try:
                async with bound:
                    await self._state_sink.mark_worker_servers_unknown(
                        worker_id=worker_id.value
                    )
            except Exception as exc:
                if isinstance(exc, TimeoutError) and bound.expired():
                    _LOG.warning(
                        "the database did not answer the refused registration's "
                        "mark-unknown within %.1fs; abandoning it",
                        _REGISTRATION_DATABASE_TIMEOUT_SECONDS,
                        extra={"worker_id": worker_id.value},
                    )
                else:
                    _LOG.error(
                        "failed to mark the disconnected worker's servers unknown",
                        extra={"worker_id": worker_id.value},
                        exc_info=True,
                    )
        _LOG.info("worker disconnected", extra={"worker_id": worker_id.value})

    async def _read_inbound(
        self,
        worker_id: WorkerId,
        session: SessionToken,
        request_iterator: AsyncIterator[pb.WorkerMessage],
    ) -> None:
        """Read the inbound stream, fast-pathing heartbeats (issue #1698).

        Heartbeats are recorded immediately (no queue, no await on DB work).
        All other messages are queued for the processor task, which runs the
        existing failure-cap logic against the DB-bound handlers. This
        prevents a slow DB from starving heartbeat liveness and falsely
        evicting a healthy worker. While the processor holds a message, log
        lines and metrics are dropped instead of queued (:class:`_Hold`).
        """

        queue: asyncio.Queue[_Received | None] = asyncio.Queue(
            maxsize=_INBOUND_QUEUE_MAXSIZE
        )
        # Set at a clean EOF: the session is ending, so a held message gets one
        # last attempt rather than holding up the teardown (issue #3614).
        stream_ended = asyncio.Event()
        hold = _Hold(queue)
        processor = asyncio.ensure_future(
            self._process_inbound(worker_id, session, queue, stream_ended, hold)
        )
        try:
            async for message in request_iterator:
                # Stamped as it is read, before any await (issue #4118). The
                # stamp rides the message to its write, retries included, and
                # the monotonic guard orders the write by it. A message still
                # being written when a newer session registers is stamped
                # before that session's reports and its teardown's write, so it
                # lands behind them however late it lands.
                received_at = self._clock.now()
                if processor.done():
                    await processor  # propagate cap-trip
                    return
                if _is_heartbeat(message):
                    self._registry.record_heartbeat(worker_id, session, received_at)
                    continue
                if hold.drop(message):
                    continue
                await queue.put((message, received_at))
            stream_ended.set()
            await queue.put(None)  # sentinel for clean EOF
            await processor
        finally:
            if not processor.done():
                processor.cancel()
                try:
                    await processor
                except asyncio.CancelledError:
                    pass
                except Exception:
                    _LOG.warning(
                        "inbound processor ended with an error",
                        extra={"worker_id": worker_id.value},
                        exc_info=True,
                    )

    async def _process_inbound(
        self,
        worker_id: WorkerId,
        session: SessionToken,
        queue: asyncio.Queue[_Received | None],
        stream_ended: asyncio.Event,
        hold: _Hold,
    ) -> None:
        """Consume queued inbound messages in order, with the failure-cap guard.

        A message the database is out for is held at the head of the queue
        (:meth:`_handle_held`); any other handler failure drops it and counts
        toward the consecutive-failure cap (issues #776, #807). Once a newer
        session has replaced this one, nothing more is handled: a message this
        session still holds or queues would land after the newer session's
        reports and set a row back to an older state (issue #3614).
        """

        consecutive_failures = 0
        while self._registry.is_current_session(worker_id, session):
            item = await queue.get()
            if item is None:
                return
            message, received_at = item
            # The get may have waited for the message.
            if not self._registry.is_current_session(worker_id, session):
                break
            # Contain a per-message handler failure so a single bad event is
            # logged and skipped rather than tearing down the whole worker
            # session (issue #776). Stream-level errors from iterating
            # request_iterator are not caught here, so a real transport drop
            # still ends the loop; CancelledError propagates so teardown is not
            # swallowed.
            #
            # The skip is bounded (issue #807): a permanently poisoned sink would
            # otherwise keep discarding every event while the session stays
            # alive. Once the failures have already reached the cap, the next
            # failure is allowed to propagate, ending the session so teardown
            # marks the worker disconnected. Any success resets the streak.
            try:
                await self._handle_held(
                    worker_id, session, message, received_at, stream_ended, hold
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # A dropped late final-snapshot result takes its release's record
                # with it (issue #4039).
                if message.WhichOneof("payload") == "command_result":
                    self._control_plane.forget_late_result(message.correlation_id)
                consecutive_failures += 1
                if consecutive_failures > _MAX_CONSECUTIVE_HANDLER_FAILURES:
                    _LOG.error(
                        "ending worker session after %d consecutive handler "
                        "failures; the state sink looks unavailable",
                        consecutive_failures,
                        extra={"worker_id": worker_id.value},
                        exc_info=True,
                    )
                    raise
                _LOG.warning(
                    "dropping a worker message after a handler error",
                    extra={"worker_id": worker_id.value},
                    exc_info=True,
                )
            else:
                consecutive_failures = 0
        _LOG.info(
            "a newer session replaced this one; dropping its queued worker messages",
            extra={"worker_id": worker_id.value},
        )

    async def _handle_held(
        self,
        worker_id: WorkerId,
        session: SessionToken,
        message: pb.WorkerMessage,
        received_at: dt.datetime,
        stream_ended: asyncio.Event,
        hold: _Hold,
    ) -> None:
        """Handle ``message``, holding it through a database outage (issue #3614).

        A failure :func:`is_transient_database_error` classifies as an outage is
        retried in place, with a capped backoff and no time budget, so the
        messages behind it wait and keep their order. The hold ends when the
        message is handled, or when the session ends, which loses it. The line
        that ends it claims no more: the retry of a late final-snapshot result
        can release nothing, and the sink's own line says what it did (issue
        #4039). At a clean EOF the message first gets one last attempt, as each
        message behind it does. Any other failure is raised, and so is an
        outage's failure on a retry the database answered a ping both just
        before and just after: that error is the message's own, and holding it
        would block the queue for good.
        Each retry is handled as one (:meth:`_handle`'s ``retry``): a failed
        attempt may have committed, so its retry publishes the frame of a write
        it finds already made (issue #4062). Every attempt carries the message's
        ``received_at``, so a retry never stamps it later (issue #4118).
        While its retries keep failing, the hold logs a WARNING again each time
        ``_HOLD_WARNING_INTERVAL`` has passed since its last one, with its age,
        its attempts and the last error's class (issue #4216).
        However the hold ends, one WARNING counts the log lines and metrics
        dropped meanwhile, those purged from the queue as it started included,
        if any (issue #4028). The hold also starts while a first attempt is
        still running after ``_FIRST_ATTEMPT_TIMEOUT_SECONDS``; that attempt is
        awaited, and its outcome decides as any first attempt's does (issue
        #4042).
        """

        attempts = 1
        deadline = asyncio.get_running_loop().call_later(
            _FIRST_ATTEMPT_TIMEOUT_SECONDS, self._start_hold, worker_id, hold, None
        )
        try:
            try:
                await self._handle(worker_id, message, received_at)
            except Exception as exc:
                if (
                    not is_transient_database_error(exc)
                    or stream_ended.is_set()
                    or not self._registry.is_current_session(worker_id, session)
                ):
                    raise
                if not hold.active:
                    self._start_hold(worker_id, hold, exc)
                else:
                    # The deadline started the hold with no error to show; this
                    # one says which bound ran out.
                    _LOG.warning(
                        "a held worker message's first attempt failed",
                        extra={"worker_id": worker_id.value},
                        exc_info=exc,
                    )
            else:
                if hold.active:
                    _LOG.info(
                        "handled a held worker message",
                        extra={"worker_id": worker_id.value, "attempts": attempts},
                    )
                return
            finally:
                deadline.cancel()
            # The hold has started, and the failure just handled logged a WARNING.
            assert hold.started_at is not None
            warned_at = self._clock.now()
            delay = _HOLD_RETRY_INITIAL_SECONDS
            while True:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stream_ended.wait(), timeout=delay)
                delay = min(delay * 2, _HOLD_RETRY_MAX_SECONDS)
                # At a clean EOF the message gets one last attempt, as each
                # message behind it does, and any failure of it drops it.
                last = stream_ended.is_set()
                answered_before = (
                    False if last else await self._database_ping.is_reachable()
                )
                # Checked after the ping, which can last as long as a connect
                # timeout.
                if not self._registry.is_current_session(worker_id, session):
                    _LOG.info(
                        "lost a held worker message: its session ended",
                        extra={"worker_id": worker_id.value, "attempts": attempts},
                    )
                    return
                attempts += 1
                try:
                    await self._handle(worker_id, message, received_at, retry=True)
                except Exception as exc:
                    if last:
                        _LOG.info(
                            "lost a held worker message: its session ended",
                            extra={"worker_id": worker_id.value, "attempts": attempts},
                        )
                        raise
                    if not is_transient_database_error(exc):
                        raise
                    # Both pings must answer: one that fails after the retry
                    # means the database went down again, not that the error
                    # is the message's own. A timeout is never its own: a
                    # database stalled on its disk answers a ping, which only
                    # reads, while its writes time out (issue #4042). Nor is
                    # a wait for a connection: other work holds the pool, as
                    # no handler takes more than one connection at a time
                    # (issue #4051).
                    if (
                        not is_database_timeout(exc)
                        and answered_before
                        and await self._database_ping.is_reachable()
                    ):
                        _LOG.error(
                            "dropping a held worker message: the database "
                            "answers, yet the message still fails as if it were "
                            "down",
                            extra={"worker_id": worker_id.value, "attempts": attempts},
                        )
                        raise
                    now = self._clock.now()
                    if now - warned_at >= _HOLD_WARNING_INTERVAL:
                        warned_at = now
                        _LOG.warning(
                            "still holding a worker message while the database "
                            "is unavailable",
                            extra={
                                "worker_id": worker_id.value,
                                "held_seconds": round(
                                    (now - hold.started_at).total_seconds()
                                ),
                                "attempts": attempts,
                                "last_error": type(exc).__name__,
                            },
                        )
                    continue
                _LOG.info(
                    "handled a held worker message",
                    extra={"worker_id": worker_id.value, "attempts": attempts},
                )
                return
        except asyncio.CancelledError:
            if hold.active:
                _LOG.info(
                    "lost a held worker message: its session ended",
                    extra={"worker_id": worker_id.value, "attempts": attempts},
                )
            raise
        finally:
            hold.active = False
            if hold.logs or hold.metrics:
                _LOG.warning(
                    "dropped %d log lines and %d metric samples during a database hold",
                    hold.logs,
                    hold.metrics,
                    extra={"worker_id": worker_id.value},
                )
            hold.logs = hold.metrics = 0

    def _start_hold(
        self, worker_id: WorkerId, hold: _Hold, failure: Exception | None
    ) -> None:
        """Start ``hold``: one WARNING, with the first attempt's failure if one
        started it, then the purge."""

        _LOG.warning(
            "holding a worker message while the database is unavailable",
            extra={"worker_id": worker_id.value},
            exc_info=failure,
        )
        hold.start(self._clock.now())

    async def _rebuild_assignments(
        self, worker_id: WorkerId, session: SessionToken
    ) -> None:
        # Snapshot the confirm epoch BEFORE reading the DB tally (#844): a placement
        # that commits AND confirms in the await below stamps a later epoch, so
        # set_assignment keeps that +1 rather than overwriting it with this stale
        # tally (which cannot yet see the just-landed commit).
        snapshot_epoch = self._registry.assignment_epoch(worker_id)
        assignments = await self._state_sink.running_assignment_ids(
            worker_id=worker_id.value
        )
        self._registry.set_assignment(worker_id, session, assignments, snapshot_epoch)

    async def _authenticate(
        self,
        context: aio.ServicerContext,
    ) -> None:
        presented = self._credential_from_metadata(context)
        if presented is None or not credential_matches(presented, self._credential):
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED, "worker credential rejected"
            )

    @staticmethod
    def _credential_from_metadata(
        context: aio.ServicerContext,
    ) -> str | None:
        for key, value in context.invocation_metadata() or ():
            text = str(value)
            if key == _AUTH_METADATA_KEY and text.startswith(_BEARER_PREFIX):
                return text[len(_BEARER_PREFIX) :]
        return None

    async def _register(
        self,
        request_iterator: AsyncIterator[pb.WorkerMessage],
        context: aio.ServicerContext,
    ) -> tuple[WorkerId, str, SessionToken, list[str], list[str], dt.datetime | None]:
        try:
            # Bounded (issue #1700): a credentialed client that connects and
            # never sends Register must not hold the RPC forever. The deadline
            # fires before any registration state exists, so the abort needs no
            # cleanup.
            first = await asyncio.wait_for(
                request_iterator.__anext__(), timeout=_REGISTRATION_TIMEOUT_SECONDS
            )
        except TimeoutError:
            await context.abort(
                grpc.StatusCode.DEADLINE_EXCEEDED,
                "no Register within the registration deadline",
            )
        except StopAsyncIteration:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "stream closed before Register",
            )

        if first.WhichOneof("payload") != "register":
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "first message must be Register",
            )

        register = first.register
        # The API persists a server's assigned worker as a UUID column
        # (assigned_worker_id), and the servers/fleet seam bridges str <-> UUID
        # at registration. Enforce the format here so a non-UUID worker id is
        # rejected loudly instead of silently breaking observed-state and
        # assignment tracking downstream (issue #99). The id is keyed in its
        # canonical form, so a non-canonical spelling still matches its stored
        # assignments and drain (issue #3542).
        try:
            worker_id = WorkerId.parse(register.worker_id)
        except InvalidWorkerIdError:
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "worker id must be a UUID (CONFIGURATION.md worker.id)",
            )

        # The end of the Worker's previous session, whose teardown's write the
        # registration repeats (issue #3745). ``None`` when this process has no
        # record of the Worker. A session still open ends at this registration's
        # instant, which supersedes it: its teardown then writes nothing, so the
        # registration makes the write itself (issue #4463). No await comes
        # between this instant and the registry write, after which the old
        # session handles nothing more, so every report it handles was stamped
        # earlier, and every report of this session is read after the ack.
        previous = self._registry.get(worker_id)
        now = self._clock.now()
        previous_end = None if previous is None else previous.disconnected_at or now
        # A set the Worker reports torn (issue #3204) is not recorded as held: it
        # neither launches it nor hydrates over it, so no start may skip its
        # hydrate for it. The registration marks its server instead (``Session``).
        held_servers = {
            hs.server_id: hs.generation for hs in register.held_servers if not hs.torn
        }
        torn_ids = list(
            dict.fromkeys(hs.server_id for hs in register.held_servers if hs.torn)
        )
        session = self._registry.register(
            Worker(
                id=worker_id,
                version=register.worker_version,
                capabilities=_capabilities_from_proto(register.capabilities),
                registered_at=now,
                last_heartbeat_at=now,
            ),
            # The working sets the Worker reports already on its persistent scratch,
            # mapped to the generation each is at (issue #763); recorded so the
            # lifecycle layer skips the destructive hydrate on a same-worker restart
            # only when the held generation is fresh enough. A duplicate server id in
            # the repeated field keeps the last (a malformed Worker would be a bug).
            held_servers=held_servers,
        )
        _LOG.info("worker registered", extra={"worker_id": worker_id.value})
        # The ids checked for a delete: the held ones, the torn ones, and the ones
        # whose scratch dir holds no working set (issue #3794). The last two are
        # checked only, never recorded as held above: they hold no world a start
        # could skip its hydrate for. A deleted server's torn set is reclaimed
        # as any other.
        checked_ids = list(
            dict.fromkeys(
                [*held_servers, *torn_ids, *register.unheld_scratch_server_ids]
            )
        )
        return (
            worker_id,
            first.correlation_id,
            session,
            checked_ids,
            torn_ids,
            previous_end,
        )

    async def _handle(
        self,
        worker_id: WorkerId,
        message: pb.WorkerMessage,
        received_at: dt.datetime,
        *,
        retry: bool = False,
    ) -> None:
        """Apply ``message``, read at ``received_at``; ``retry`` when an earlier
        attempt of it failed.

        That attempt may have committed with its answer lost, so a retry tells
        the sinks to publish the frame of a write they find already made (issue
        #4062). A status change is stamped ``received_at`` (issue #4118), and a
        command result carries it to the write it converges (issue #4117).
        """

        payload = message.WhichOneof("payload")
        if payload == "command_result":
            # Match the result to its in-flight command by command_id, carried as
            # the enclosing message's correlation_id (CONTROL_PLANE.md Section 3).
            # The reporting worker is passed so a result forged for another
            # worker's command is dropped, not applied (issue #789). Awaited
            # because a late final-snapshot result drives the held-assignment clear
            # through the late-snapshot sink (issue #891); the common match path is
            # still synchronous dict work that returns without awaiting.
            await self._control_plane.resolve(
                message.correlation_id,
                worker_id,
                message.command_result,
                received_at=received_at,
                retry=retry,
            )
            return
        if payload != "event":
            return
        # The Worker's authoritative event time, carried once on the enclosing
        # message; relayed so a queued subscriber sees true event time rather
        # than the relay's send time. None when the Worker left it unset/zero.
        emitted_at = _emitted_at_from_proto(message)
        event = message.event.WhichOneof("event")
        if event == "status_change":
            await self._reconcile_status(
                worker_id, message.event, emitted_at, received_at, retry=retry
            )
        elif event == "log_line":
            self._relay_log(message.event, emitted_at)
        elif event == "metrics":
            self._relay_metrics(message.event, emitted_at)

    async def _reconcile_status(
        self,
        worker_id: WorkerId,
        event: pb.Event,
        emitted_at: dt.datetime | None,
        received_at: dt.datetime,
        *,
        retry: bool,
    ) -> None:
        state = _STATE_BY_PROTO.get(event.status_change.state)
        if state is None or not event.server_id:
            return
        # The sink also relays the applied transition to subscribed clients
        # (FR-MON-1), right after its commit: every observed-state write
        # publishes through that one seam (issue #3212), so the live frame's
        # detail, crash reason and event time are handed over with the state.
        await self._state_sink.record_observed_state(
            server_id=event.server_id,
            worker_id=worker_id.value,
            state=state,
            observed_at=received_at,
            detail=event.status_change.detail,
            reason=_CRASH_REASON_BY_PROTO.get(event.status_change.crash_reason, ""),
            emitted_at=emitted_at,
            retry=retry,
        )

    def _relay_log(self, event: pb.Event, emitted_at: dt.datetime | None) -> None:
        """Relay a server log line to subscribed clients (FR-MON-2)."""

        if not event.server_id:
            return
        self._real_time_events.publish(
            server_id=event.server_id,
            event=RealTimeEvent(
                stream=EventStream.LOG,
                payload={
                    "line": event.log_line.line,
                    "stream": _LOG_STREAM_BY_PROTO.get(event.log_line.stream, "stdout"),
                },
                emitted_at=emitted_at,
            ),
        )

    def _relay_metrics(self, event: pb.Event, emitted_at: dt.datetime | None) -> None:
        """Relay a runtime-metrics sample to subscribed clients (FR-MON-3).

        ``player_names`` is a list when the Worker read the names, ``[]`` when
        nobody is online, and ``None`` when the Worker could not read them
        (#4985).
        """

        if not event.server_id:
            return
        self._real_time_events.publish(
            server_id=event.server_id,
            event=RealTimeEvent(
                stream=EventStream.METRICS,
                payload={
                    "cpu_millis": event.metrics.cpu_millis,
                    "memory_bytes": event.metrics.memory_bytes,
                    "player_count": event.metrics.player_count,
                    "player_names": list(event.metrics.player_names.names)
                    if event.metrics.HasField("player_names")
                    else None,
                },
                emitted_at=emitted_at,
            ),
        )

    def _register_ack(
        self,
        *,
        correlation_id: str,
        unknown_held_server_ids: list[str] | None = None,
    ) -> pb.ApiMessage:
        ack = pb.RegisterAck()
        ack.heartbeat_interval.FromTimedelta(self._heartbeat_interval)
        ack.transfer_deadline.FromTimedelta(self._transfer_deadline)
        if unknown_held_server_ids:
            ack.unknown_held_server_ids.extend(unknown_held_server_ids)
        msg = pb.ApiMessage(correlation_id=correlation_id, register_ack=ack)
        msg.sent_at.FromDatetime(self._clock.now())
        return msg


def _bind_port(
    server: aio.Server,
    *,
    address: str,
    cert_file: str | None,
    key_file: str | None,
    insecure: bool,
) -> None:
    """Bind the listener over TLS when a cert/key pair is given, else plaintext.

    Server-side TLS encrypts the control channel (NFR-SEC-1): with both
    ``cert_file`` and ``key_file`` the listener uses
    ``grpc.ssl_server_credentials`` (no client-cert verification — M1 ships
    server-side TLS only; the Worker credential authenticates the Worker). With
    neither, ``insecure`` must be true and the listener binds plaintext with a
    loud startup WARNING, for local development, a TLS-terminating proxy, or a
    private network of first-party services. The required-unless-insecure rule
    itself is enforced upstream at the edge (app factory), mirroring the Worker.
    """

    if cert_file is not None and key_file is not None:
        with open(key_file, "rb") as key_handle:
            private_key = key_handle.read()
        with open(cert_file, "rb") as cert_handle:
            certificate_chain = cert_handle.read()
        credentials = grpc.ssl_server_credentials([(private_key, certificate_chain)])
        server.add_secure_port(address, credentials)
        return
    _LOG.warning(
        "control-plane gRPC server bound WITHOUT TLS (control.tls.insecure=true); "
        "use only for local development, behind a TLS-terminating proxy, or on a "
        "private network whose only members are first-party services with the gRPC "
        "port unpublished, such as the shipped compose stack's; a Worker on another "
        "host needs TLS first: on this listener (control.tls.cert_file/key_file) "
        "or at a proxy it dials"
    )
    server.add_insecure_port(address)


def make_grpc_server(
    *,
    registry: WorkerRegistry,
    clock: Clock,
    worker_credential: str,
    heartbeat_timeout: dt.timedelta,
    transfer_deadline: dt.timedelta,
    control_plane: ControlPlaneState,
    state_sink: ServerStateSink,
    real_time_events: RealTimeEvents,
    database_ping: DatabasePing,
    host: str,
    port: int,
    cert_file: str | None = None,
    key_file: str | None = None,
    insecure: bool = False,
) -> tuple[aio.Server, WorkerSessionServicer]:
    """Build (but do not start) the control-plane gRPC server bound to host:port.

    The listener serves over TLS when ``cert_file``/``key_file`` are given, else
    plaintext when ``insecure`` is set (NFR-SEC-1). The required-unless-insecure
    rule is enforced at the edge before this is called. The servicer is returned
    too, so shutdown can wait for its Session teardowns
    (:meth:`WorkerSessionServicer.drain_teardowns`).
    """

    server = aio.server(options=_server_options(heartbeat_timeout))
    servicer = WorkerSessionServicer(
        registry=registry,
        clock=clock,
        worker_credential=worker_credential,
        heartbeat_timeout=heartbeat_timeout,
        transfer_deadline=transfer_deadline,
        control_plane=control_plane,
        state_sink=state_sink,
        real_time_events=real_time_events,
        database_ping=database_ping,
    )
    add_WorkerServiceServicer_to_server(servicer, server)
    # gRPC needs an IPv6 literal bracketed (issue #4764); a ``:`` marks one, the
    # same sniff uvicorn and the metrics listener use for ``server.host``.
    _bind_port(
        server,
        address=f"[{host}]:{port}" if ":" in host else f"{host}:{port}",
        cert_file=cert_file,
        key_file=key_file,
        insecure=insecure,
    )
    return server, servicer
