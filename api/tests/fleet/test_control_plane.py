"""In-process integration tests for the control-plane command dispatch path.

Starts a real grpc.aio server with the session servicer and a shared
:class:`ControlPlaneState`, dials it with a real client, registers a worker, then
exercises :class:`GrpcControlPlane.dispatch` end to end (CONTROL_PLANE.md
Sections 3, 5):

- a dispatched command rides the worker's outbound stream; the worker answers a
  CommandResult correlated by command_id and dispatch returns the typed result;
- a failure CommandResult maps to the typed failure code, with RCON output
  carried through on success;
- dispatch to a worker with no live session raises WorkerNotConnectedError;
- a command the worker never answers raises CommandTimedOutError.

No Postgres; runs in the unit-runnable suite.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import AsyncIterator

import pytest
from google.protobuf.timestamp_pb2 import Timestamp
from grpc import aio

from mc_server_dashboard_api.fleet.adapters.control_plane import (
    ControlPlaneState,
    GrpcControlPlane,
    StaleSessionError,
    _to_result,
)
from mc_server_dashboard_api.fleet.adapters.grpc_server import WorkerSessionServicer
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.domain.control_plane import (
    EXPIRY_MARGIN_SECONDS,
    CloseBedrockTunnelCommand,
    Command,
    CommandResultCode,
    CommandTimedOutError,
    EditFileCommand,
    FileAccessReason,
    FileEntryKind,
    LaunchMode,
    ListFilesCommand,
    OpenBedrockTunnelCommand,
    ReadFileCommand,
    ReclaimDeletedServerCommand,
    ServerCommandCommand,
    SessionEndedError,
    SnapshotCommand,
    StartServerCommand,
    TransferFailureReason,
    TunnelDialCommand,
    WorkerNotConnectedError,
)
from mc_server_dashboard_api.fleet.domain.late_snapshot_sink import (
    LateSnapshotResultSink,
)
from mc_server_dashboard_api.fleet.domain.late_stop_sink import LateStopResultSink
from mc_server_dashboard_api.fleet.domain.value_objects import DriverKind, WorkerId
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from mcsd.controlplane.v1.control_plane_pb2_grpc import (
    WorkerServiceStub,
    add_WorkerServiceServicer_to_server,
)
from tests.fleet.fakes import (
    FakeClock,
    FakeDatabasePing,
    FakeServerStateSink,
    RecordingRealTimeEvents,
)

_T0 = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_TIMEOUT = dt.timedelta(seconds=30)
_TRANSFER_DEADLINE = dt.timedelta(seconds=660)
_CREDENTIAL = "shared-worker-secret"
# Registers through the real gRPC servicer, which requires a UUID worker id
# (issue #99); the fleet WorkerId value object itself stays free-form.
_WORKER = "22222222-2222-2222-2222-222222222222"


def _register_message() -> pb.WorkerMessage:
    caps = pb.WorkerCapabilities(drivers=[pb.EXECUTION_DRIVER_KIND_CONTAINER])
    return pb.WorkerMessage(
        correlation_id="reg-1",
        register=pb.Register(
            worker_id=_WORKER, worker_version="1.0.0", capabilities=caps
        ),
    )


class _Harness:
    def __init__(self, *, command_timeout: float = 5.0) -> None:
        self.state = ControlPlaneState()
        self.clock = FakeClock(_T0)
        self.control_plane = GrpcControlPlane(
            self.state, clock=self.clock, timeout_seconds=command_timeout
        )
        self.registry = InMemoryWorkerRegistry(
            clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT
        )
        self._server: aio.Server | None = None
        self._channel: aio.Channel | None = None

    async def start(self) -> WorkerServiceStub:
        server = aio.server()
        servicer = WorkerSessionServicer(
            registry=self.registry,
            clock=FakeClock(_T0),
            worker_credential=_CREDENTIAL,
            heartbeat_timeout=_TIMEOUT,
            transfer_deadline=_TRANSFER_DEADLINE,
            control_plane=self.state,
            state_sink=FakeServerStateSink(),
            real_time_events=RecordingRealTimeEvents(),
            database_ping=FakeDatabasePing(),
        )
        add_WorkerServiceServicer_to_server(servicer, server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        self._server = server
        self._channel = aio.insecure_channel(f"127.0.0.1:{port}")
        return WorkerServiceStub(self._channel)

    async def stop(self) -> None:
        if self._channel is not None:
            await self._channel.close()
        if self._server is not None:
            await self._server.stop(grace=None)


@pytest.fixture
async def harness() -> AsyncIterator[_Harness]:
    h = _Harness()
    try:
        yield h
    finally:
        await h.stop()


def _auth() -> list[tuple[str, str]]:
    return [("authorization", f"Bearer {_CREDENTIAL}")]


async def _registered_call(
    harness: _Harness, stub: WorkerServiceStub
) -> aio.StreamStreamCall:
    call = stub.Session(metadata=_auth())
    await call.write(_register_message())
    await call.read()  # ack
    # Wait until the servicer has registered this worker's outbound session.
    for _ in range(100):
        if harness.state.outbound_for(WorkerId(_WORKER)) is not None:
            return call
        await asyncio.sleep(0.01)
    raise AssertionError("session was not opened in time")


async def test_dispatch_correlates_command_result(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)

    async def worker_echo() -> None:
        # Read the pushed command and answer a success result for its command_id.
        msg = await call.read()
        assert msg.WhichOneof("payload") == "api_command"
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(
                    success=True, command_output="players: 3"
                ),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    result = await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=ServerCommandCommand(line="list"),
    )
    await echo

    assert result.success
    assert result.output == "players: 3"
    await call.done_writing()


async def test_dispatch_read_file_carries_bytes_back(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)

    async def worker_echo() -> None:
        msg = await call.read()
        assert msg.api_command.WhichOneof("command") == "read_file"
        assert msg.api_command.read_file.path == "server.properties"
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(
                    success=True, file_content=b"\x00\x01motd"
                ),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    result = await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=ReadFileCommand(path="server.properties"),
    )
    await echo

    assert result.success
    assert result.file_content == b"\x00\x01motd"
    await call.done_writing()


async def test_dispatch_edit_file_carries_content(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)

    async def worker_echo() -> None:
        msg = await call.read()
        assert msg.api_command.WhichOneof("command") == "edit_file"
        assert msg.api_command.edit_file.path == "ops.json"
        assert msg.api_command.edit_file.content == b"[]"
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    result = await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=EditFileCommand(path="ops.json", content=b"[]"),
    )
    await echo

    assert result.success
    await call.done_writing()


async def test_dispatch_list_files_carries_listing_back(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)

    async def worker_echo() -> None:
        msg = await call.read()
        assert msg.api_command.WhichOneof("command") == "list_files"
        assert msg.api_command.list_files.path == "plugins"
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(
                    success=True,
                    file_listing=pb.FileListing(
                        entries=[
                            pb.FileEntry(
                                name="config.yml",
                                kind=pb.FILE_ENTRY_KIND_FILE,
                                size=128,
                            ),
                            pb.FileEntry(
                                name="data", kind=pb.FILE_ENTRY_KIND_DIRECTORY, size=0
                            ),
                            pb.FileEntry(
                                name="link", kind=pb.FILE_ENTRY_KIND_SYMLINK, size=4
                            ),
                            pb.FileEntry(
                                name="fifo", kind=pb.FILE_ENTRY_KIND_OTHER, size=0
                            ),
                            # A kind the API does not know is never offered to
                            # open.
                            pb.FileEntry(name="unknown", size=0),
                        ],
                        truncated=True,
                    ),
                ),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    result = await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=ListFilesCommand(path="plugins"),
    )
    await echo

    assert result.success
    assert result.file_listing is not None
    assert result.file_listing.truncated is True
    assert [(e.name, e.kind, e.size) for e in result.file_listing.entries] == [
        ("config.yml", FileEntryKind.FILE, 128),
        ("data", FileEntryKind.DIRECTORY, 0),
        ("link", FileEntryKind.SYMLINK, 4),
        ("fifo", FileEntryKind.OTHER, 0),
        ("unknown", FileEntryKind.OTHER, 0),
    ]
    await call.done_writing()


@pytest.mark.parametrize(
    ("wire_code", "domain_code"),
    [
        (pb.COMMAND_ERROR_CODE_INVALID_STATE, CommandResultCode.INVALID_STATE),
        # RCON dropped a console command without replying (issue #3366).
        (pb.COMMAND_ERROR_CODE_COMMAND_DROPPED, CommandResultCode.COMMAND_DROPPED),
        # server.properties is not a regular file or is too large (issue #3347).
        (
            pb.COMMAND_ERROR_CODE_SERVER_PROPERTIES_UNREADABLE,
            CommandResultCode.SERVER_PROPERTIES_UNREADABLE,
        ),
        # The command outwaited its budget before it started (issue #3305).
        (pb.COMMAND_ERROR_CODE_EXPIRED, CommandResultCode.EXPIRED),
        # The Worker's backend did not answer, or a leftover container of the
        # server could not be ended (issues #3673, #3678).
        (pb.COMMAND_ERROR_CODE_UNAVAILABLE, CommandResultCode.UNAVAILABLE),
        # The server's working set is torn (issue #3204).
        (pb.COMMAND_ERROR_CODE_WORKING_SET_TORN, CommandResultCode.WORKING_SET_TORN),
    ],
)
async def test_dispatch_failure_maps_typed_code(
    harness: _Harness,
    wire_code: pb.CommandErrorCode.ValueType,
    domain_code: CommandResultCode,
) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)

    async def worker_reject() -> None:
        msg = await call.read()
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(
                    success=False,
                    error=pb.CommandError(code=wire_code, message="running"),
                ),
            )
        )

    rejecter = asyncio.ensure_future(worker_reject())
    result = await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21.1",
        ),
    )
    await rejecter

    assert not result.success
    assert result.code is domain_code
    assert result.message == "running"
    await call.done_writing()


@pytest.mark.parametrize(
    ("wire_reason", "domain_reason"),
    [
        (pb.FILE_ACCESS_REASON_UNSPECIFIED, FileAccessReason.UNSPECIFIED),
        (pb.FILE_ACCESS_REASON_IS_A_DIRECTORY, FileAccessReason.IS_A_DIRECTORY),
        (pb.FILE_ACCESS_REASON_NOT_A_DIRECTORY, FileAccessReason.NOT_A_DIRECTORY),
        (pb.FILE_ACCESS_REASON_SYMLINK_REFUSED, FileAccessReason.SYMLINK_REFUSED),
        (
            pb.FILE_ACCESS_REASON_PAYLOAD_TOO_LARGE,
            FileAccessReason.PAYLOAD_TOO_LARGE,
        ),
    ],
)
def test_to_result_carries_file_access_reason(
    wire_reason: "pb.FileAccessReason.ValueType", domain_reason: FileAccessReason
) -> None:
    """The wire file_access_reason maps onto the domain reason (issue #548)."""

    message = pb.CommandResult(
        success=False,
        error=pb.CommandError(
            code=pb.COMMAND_ERROR_CODE_FILE_ACCESS_DENIED,
            message="denied",
            file_access_reason=wire_reason,
        ),
    )
    result = _to_result(message)
    assert result.code is CommandResultCode.FILE_ACCESS_DENIED
    assert result.file_access_reason is domain_reason


def test_to_result_carries_a_declared_held_generation() -> None:
    """A Worker-declared retention reaches the domain result (issue #2481)."""

    result = _to_result(pb.CommandResult(success=True, held_generation=9))

    assert result.held_generation == 9


def test_to_result_reports_no_held_generation_when_the_field_is_absent() -> None:
    """Absence must not read back as 0 (issue #2481).

    A snapshot that GC'd the scratch, and any Worker too old to set the field,
    leave it unset. Proto3 scalars default to 0 on read, so the mapping has to
    test presence — reading 0 as a declaration would record a held generation for
    a working set no Worker claimed.
    """

    result = _to_result(pb.CommandResult(success=True))

    assert result.held_generation is None


@pytest.mark.parametrize(
    ("said", "read"),
    [(True, True), (False, False), (None, None)],
    ids=["began", "did-not-begin", "not-said"],
)
def test_to_result_reads_whether_a_failed_hydrates_swap_began(
    said: bool | None, read: bool | None
) -> None:
    """A hydrate's word on its swap reaches the domain result as said (#4041).

    The API puts back its ``awaiting_hydrate`` mark only on ``False``. An older
    Worker never sets the field, and a proto3 bool reads ``False`` when unset, so
    the mapping has to test presence: reading the default would put the mark back
    over a working set that Worker may have replaced.
    """

    error = pb.CommandError(code=pb.COMMAND_ERROR_CODE_TRANSFER_FAILED, message="x")
    if said is not None:
        error.swap_began = said

    result = _to_result(pb.CommandResult(success=False, error=error))

    assert (result.code, result.swap_began) == (CommandResultCode.TRANSFER_FAILED, read)


@pytest.mark.parametrize(
    ("wire", "read"),
    [
        # A hydrate's member-name refusal (issue #3976).
        (
            pb.TRANSFER_FAILURE_REASON_MEMBER_NAME_REFUSED,
            TransferFailureReason.MEMBER_NAME_REFUSED,
        ),
        # A snapshot refused over corrupt region files (issue #900).
        (
            pb.TRANSFER_FAILURE_REASON_WORKING_SET_CORRUPT,
            TransferFailureReason.WORKING_SET_CORRUPT,
        ),
    ],
)
def test_to_result_reads_a_failed_transfers_named_reason(
    wire: pb.TransferFailureReason.ValueType, read: TransferFailureReason
) -> None:
    """A failed transfer's named reason reaches the domain result."""

    error = pb.CommandError(
        code=pb.COMMAND_ERROR_CODE_TRANSFER_FAILED,
        message="x",
        transfer_failure_reason=wire,
    )

    result = _to_result(pb.CommandResult(success=False, error=error))

    assert result.transfer_failure_reason is read


@pytest.mark.parametrize(
    ("mode", "wire"),
    [
        (LaunchMode.FORGE_ARGSFILE, pb.LAUNCH_MODE_FORGE_ARGSFILE),
        (LaunchMode.NEOFORGE_ARGSFILE, pb.LAUNCH_MODE_NEOFORGE_ARGSFILE),
    ],
)
async def test_start_carries_an_installer_launch_mode_on_the_wire(
    harness: _Harness, mode: LaunchMode, wire: pb.LaunchMode.ValueType
) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    received: list[pb.StartServer] = []

    async def worker_echo() -> None:
        msg = await call.read()
        received.append(msg.api_command.start)
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21.8",
            launch_mode=mode,
        ),
    )
    await echo

    assert received[0].launch_mode == wire
    await call.done_writing()


async def test_start_carries_jar_launch_mode_on_the_wire(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    received: list[pb.StartServer] = []

    async def worker_echo() -> None:
        msg = await call.read()
        received.append(msg.api_command.start)
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21.1",
            launch_mode=LaunchMode.JAR,
        ),
    )
    await echo

    assert received[0].launch_mode == pb.LAUNCH_MODE_JAR
    await call.done_writing()


async def test_start_carries_memory_limit_bytes_on_the_wire(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    received: list[pb.StartServer] = []

    async def worker_echo() -> None:
        msg = await call.read()
        received.append(msg.api_command.start)
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21.1",
            memory_limit_bytes=2048 * 1024 * 1024,
        ),
    )
    await echo

    assert received[0].memory_limit_bytes == 2048 * 1024 * 1024
    await call.done_writing()


async def test_start_carries_cpu_millis_on_the_wire(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    received: list[pb.StartServer] = []

    async def worker_echo() -> None:
        msg = await call.read()
        received.append(msg.api_command.start)
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21.1",
            cpu_millis=2000,
        ),
    )
    await echo

    assert received[0].cpu_millis == 2000
    await call.done_writing()


async def test_start_defaults_memory_limit_bytes_to_zero(harness: _Harness) -> None:
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    received: list[pb.StartServer] = []

    async def worker_echo() -> None:
        msg = await call.read()
        received.append(msg.api_command.start)
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=StartServerCommand(
            driver=DriverKind.CONTAINER,
            jar_relpath="server.jar",
            minecraft_version="1.21.1",
        ),
    )
    await echo

    assert received[0].memory_limit_bytes == 0
    assert received[0].cpu_millis == 0
    await call.done_writing()


async def test_dispatch_to_unconnected_worker_raises(harness: _Harness) -> None:
    await harness.start()
    with pytest.raises(WorkerNotConnectedError) as excinfo:
        await harness.control_plane.dispatch(
            worker_id=WorkerId("ghost"),
            server_id=str(uuid.uuid4()),
            command=ServerCommandCommand(line="list"),
        )
    # Nothing was queued, so the command definitely did not run (issue #3781).
    assert not isinstance(excinfo.value, SessionEndedError)


async def test_dispatch_fails_fast_on_worker_disconnect(harness: _Harness) -> None:
    # A command in flight when the worker's session ends must fail immediately,
    # not ride out the (long) command timeout. It fails as SessionEndedError, a
    # WorkerNotConnectedError the caller can tell from a Worker that was never
    # connected: this command may have reached the Worker and run (issue #3781).
    stub = await harness.start()
    call = await _registered_call(harness, stub)

    async def disconnect_after_command() -> None:
        # Wait for the command to ride the outbound stream, then end the session.
        await call.read()
        await call.done_writing()

    dropper = asyncio.ensure_future(disconnect_after_command())
    with pytest.raises(SessionEndedError):
        # The harness command timeout is 5s; failing fast returns well under it.
        await asyncio.wait_for(
            harness.control_plane.dispatch(
                worker_id=WorkerId(_WORKER),
                server_id=str(uuid.uuid4()),
                command=ServerCommandCommand(line="list"),
            ),
            timeout=2.0,
        )
    await dropper


async def test_dispatch_times_out_when_unanswered() -> None:
    harness = _Harness(command_timeout=0.2)
    try:
        stub = await harness.start()
        call = await _registered_call(harness, stub)
        with pytest.raises(CommandTimedOutError):
            await harness.control_plane.dispatch(
                worker_id=WorkerId(_WORKER),
                server_id=str(uuid.uuid4()),
                command=ServerCommandCommand(line="list"),
            )
        await call.done_writing()
    finally:
        await harness.stop()


async def test_timeout_override_extends_the_deadline_for_one_dispatch() -> None:
    # A slow command (the start's hydrate phase, #822) that outlasts the tiny
    # default deadline still resolves when dispatched with a longer override,
    # rather than raising CommandTimedOutError.
    harness = _Harness(command_timeout=0.1)
    try:
        stub = await harness.start()
        call = await _registered_call(harness, stub)

        async def slow_worker_echo() -> None:
            msg = await call.read()
            # Answer AFTER the default 0.1s deadline but within the override.
            await asyncio.sleep(0.3)
            await call.write(
                pb.WorkerMessage(
                    correlation_id=msg.api_command.command_id,
                    command_result=pb.CommandResult(success=True),
                )
            )

        echo = asyncio.ensure_future(slow_worker_echo())
        result = await harness.control_plane.dispatch(
            worker_id=WorkerId(_WORKER),
            server_id=str(uuid.uuid4()),
            command=ServerCommandCommand(line="list"),
            timeout_override=5.0,
        )
        await echo

        assert result.success
        await call.done_writing()
    finally:
        await harness.stop()


async def test_stale_session_teardown_does_not_fail_new_sessions_pending() -> None:
    # A worker reconnects on session B; an in-flight command is registered under
    # B. A delayed teardown of the OLD session A then fires fail_worker_pending
    # with A's token. Because A is no longer the worker's current session, B's
    # pending future must NOT be failed (it can still be answered on B's stream).
    state = ControlPlaneState()
    worker = WorkerId(_WORKER)
    session_a = 1
    session_b = 2

    state.open_session(worker, session_a)
    state.open_session(worker, session_b)  # the reconnect; B is now current
    future = state.register_pending("cmd-1", worker)

    state.fail_worker_pending(worker, session_a, WorkerNotConnectedError(worker.value))

    assert not future.done()


async def test_current_session_teardown_fails_its_pending_fast() -> None:
    # The normal disconnect: the tearing-down session is still the worker's
    # current one, so its in-flight command fails fast instead of riding out the
    # command timeout.
    state = ControlPlaneState()
    worker = WorkerId(_WORKER)
    session = 1

    state.open_session(worker, session)
    future = state.register_pending("cmd-1", worker)

    state.fail_worker_pending(worker, session, WorkerNotConnectedError(worker.value))

    assert future.done()
    with pytest.raises(WorkerNotConnectedError):
        future.result()


async def test_resolve_ignores_result_from_non_owning_worker() -> None:
    # A command is dispatched to one worker, but a CommandResult arrives bearing
    # its command_id from a DIFFERENT worker (a forged report). The future must
    # NOT be resolved; the command stays in flight to time out normally
    # (defense-in-depth, issue #789).
    state = ControlPlaneState()
    owner = WorkerId(_WORKER)
    intruder = WorkerId("33333333-3333-3333-3333-333333333333")

    future = state.register_pending("cmd-1", owner)
    await state.resolve(
        "cmd-1", intruder, pb.CommandResult(success=True), received_at=_T0
    )

    assert not future.done()


async def test_resolve_accepts_result_from_owning_worker() -> None:
    # The owning worker's result for its own command resolves the future, even
    # after a forged result from another worker was dropped first (issue #789).
    state = ControlPlaneState()
    owner = WorkerId(_WORKER)
    intruder = WorkerId("33333333-3333-3333-3333-333333333333")

    future = state.register_pending("cmd-1", owner)
    await state.resolve(
        "cmd-1", intruder, pb.CommandResult(success=False), received_at=_T0
    )
    assert not future.done()

    await state.resolve("cmd-1", owner, pb.CommandResult(success=True), received_at=_T0)

    assert future.done()
    assert future.result()[0].success


class _RecordingLateSnapshotSink(LateSnapshotResultSink):
    """Records late-snapshot clear calls for assertions (issue #891)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, CommandResultCode, str | None]] = []
        # The instant each call says the result was read (issue #4117).
        self.received: list[dt.datetime] = []

    async def clear_held_assignment_on_late_snapshot(
        self,
        *,
        server_id: str,
        worker_id: str,
        code: CommandResultCode,
        message: str | None,
        transfer_failure_reason: TransferFailureReason,
        received_at: dt.datetime,
        retry: bool = False,
        hold: dt.datetime | None = None,
    ) -> None:
        self.calls.append((server_id, worker_id, code, message))
        self.received.append(received_at)


_SERVER = "44444444-4444-4444-4444-444444444444"


def _failed_transfer_result() -> pb.CommandResult:
    return pb.CommandResult(
        success=False,
        error=pb.CommandError(code=pb.COMMAND_ERROR_CODE_TRANSFER_FAILED),
    )


async def test_late_failed_snapshot_forwards_the_worker_message() -> None:
    # Issue #2766: the Worker's error text is the only thing that names WHY the late
    # snapshot failed — including the data-plane URL the Worker was handed, which is
    # how a compose-internal default on a second host is read off the failure
    # (#2595/#2765). It must reach the sink verbatim, not be dropped for the bare
    # outcome, or the consumer can only guess at a cause.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)
    detail = (
        "instancemanager: snapshot: datatransfer: snapshot request: Post "
        '"http://api:8000/api/data-plane/communities/c/servers/s/working-set": '
        "dial tcp: lookup api on 127.0.0.11:53: no such host"
    )

    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")  # dispatch timeout
    await state.resolve(
        "cmd-1",
        owner,
        pb.CommandResult(
            success=False,
            error=pb.CommandError(
                code=pb.COMMAND_ERROR_CODE_TRANSFER_FAILED, message=detail
            ),
        ),
        received_at=_T0,
    )

    assert sink.calls == [
        (_SERVER, owner.value, CommandResultCode.TRANSFER_FAILED, detail)
    ]


async def test_late_failed_snapshot_without_a_message_falls_back_to_the_code() -> None:
    # A failure the Worker reported with no text still names something: the error
    # code, the same fallback every other failed-command log takes
    # (``message or status.value`` — command_dispatch.py, _final_snapshot,
    # snapshot_scheduler.py). Issue #2766.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)

    assert sink.calls == [
        (_SERVER, owner.value, CommandResultCode.TRANSFER_FAILED, "transfer_failed")
    ]


@pytest.mark.parametrize(
    ("wire", "code"),
    [
        (pb.COMMAND_ERROR_CODE_BUSY, CommandResultCode.BUSY),
        (pb.COMMAND_ERROR_CODE_UNAVAILABLE, CommandResultCode.UNAVAILABLE),
    ],
)
async def test_late_refused_snapshot_hands_the_sink_its_code(
    wire: pb.CommandErrorCode.ValueType, code: CommandResultCode
) -> None:
    # Issue #3697: a late BUSY or UNAVAILABLE keeps the held assignment, so the
    # sink must be told which refusal it was, not only that the snapshot failed.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")
    await state.resolve(
        "cmd-1",
        owner,
        pb.CommandResult(
            success=False,
            error=pb.CommandError(code=wire, message="a leftover may still run"),
        ),
        received_at=_T0,
    )

    assert sink.calls == [(_SERVER, owner.value, code, "a leftover may still run")]


async def test_late_snapshot_from_non_owning_worker_is_ignored() -> None:
    # The late snapshot result is forged by a DIFFERENT worker than the one the
    # snapshot was dispatched to. The #789 ownership guard drops it: the sink is
    # never called, and the record is left so the owning worker's report still wins.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)
    intruder = WorkerId("33333333-3333-3333-3333-333333333333")

    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")
    await state.resolve("cmd-1", intruder, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []

    # The owning worker's later report still clears it.
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == [
        (_SERVER, owner.value, CommandResultCode.TRANSFER_FAILED, "transfer_failed")
    ]


async def test_late_successful_snapshot_clears_held_assignment() -> None:
    # A late SUCCESS (the publish landed but the response was slow) clears too: the
    # snapshot exists, so the held assignment is released now rather than left to
    # the stale-stop arm. ``code=OK`` distinguishes it from the failed case.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")
    await state.resolve("cmd-1", owner, pb.CommandResult(success=True), received_at=_T0)

    assert sink.calls == [(_SERVER, owner.value, CommandResultCode.OK, None)]


@pytest.mark.parametrize("abandoned", ["timed-out", "cancelled"])
async def test_a_late_snapshot_result_reaches_the_sink_with_the_instant_it_was_read(
    abandoned: str,
) -> None:
    # The sink records a refusal, or a release it fails to write, for the
    # reconciler with the instant the result was read, not handled (issue
    # #4117). Both ways a final snapshot is abandoned hand it on.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)
    future = state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    if abandoned == "timed-out":
        state.discard_pending("cmd-1")
    else:
        future.cancel()
    read_at = _T0 + dt.timedelta(seconds=1)

    await state.resolve(
        "cmd-1", owner, pb.CommandResult(success=True), received_at=read_at
    )

    assert sink.received == [read_at]


async def test_unmatched_non_snapshot_result_is_dropped() -> None:
    # An unmatched result that is NOT a timed-out snapshot (a non-snapshot command,
    # or a snapshot that resolved on time) leaves the sink untouched — still just a
    # dropped late/duplicate result (issue #891 leaves the historical path intact).
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    # A non-snapshot command that timed out: no late-snapshot record is kept.
    state.register_pending("cmd-1", owner)
    state.discard_pending("cmd-1")
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []

    # An entirely unknown command_id (never registered) is also just dropped.
    await state.resolve(
        "cmd-unknown", owner, pb.CommandResult(success=True), received_at=_T0
    )
    assert sink.calls == []


class _RecordingLateStopSink(LateStopResultSink):
    """Records late EXPIRED stop answers for assertions (issue #3736)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dt.datetime]] = []

    def record_late_expired_stop(
        self, *, server_id: str, received_at: dt.datetime
    ) -> None:
        self.calls.append((server_id, received_at))


@pytest.mark.parametrize("newer", ["stop", "final snapshot"])
async def test_late_expired_for_an_older_stop_dispatch_is_dropped(newer: str) -> None:
    # Issue #3736, the owner's first condition: only the server's latest stop
    # dispatch is credited. Once a newer stop or final snapshot of the server is
    # sent, the older stop's late EXPIRED says nothing about it. Crediting the
    # answer would let the reconciler re-send a stop over one that may be running
    # (#930).
    sink = _RecordingLateStopSink()
    state = ControlPlaneState(late_stop_sink=sink)
    owner = WorkerId(_WORKER)

    state.register_pending("stop-1", owner, stop_server_id=_SERVER)
    state.discard_pending("stop-1")  # dispatch timeout
    if newer == "stop":
        state.register_pending("stop-2", owner, stop_server_id=_SERVER)
    else:
        state.register_pending("snapshot-2", owner, snapshot_server_id=_SERVER)
    await state.resolve(
        "stop-1",
        owner,
        pb.CommandResult(
            success=False,
            error=pb.CommandError(code=pb.COMMAND_ERROR_CODE_EXPIRED),
        ),
        received_at=_T0,
    )

    assert sink.calls == []


async def test_resolved_snapshot_leaves_no_late_record() -> None:
    # A snapshot that resolves ON TIME drops its in-flight record, so a later
    # duplicate result for the same command_id is not mistaken for a late snapshot.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    future = state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    await state.resolve("cmd-1", owner, pb.CommandResult(success=True), received_at=_T0)
    assert future.done()

    # A duplicate (the record is gone) is dropped, not routed to the sink.
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []


async def test_disconnect_drops_in_flight_snapshot_record() -> None:
    # A worker disconnect fails its in-flight snapshot future; the in-flight record
    # is dropped too (the upload died with the worker's ctx, #847 DISCONNECT), so a
    # spurious late result cannot later clear via the sink.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)
    session = 1

    state.open_session(owner, session)
    future = state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.fail_worker_pending(owner, session, WorkerNotConnectedError(owner.value))
    assert future.done()

    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []


async def test_disconnect_drops_already_promoted_late_snapshot() -> None:
    # A snapshot dispatch TIMED OUT (its record was promoted to _late_snapshots),
    # then the worker disconnected before any late result arrived. The disconnect
    # drops the promoted record so it never accretes (issue #891) — and a spurious
    # later result for it routes nowhere.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)
    session = 1

    state.open_session(owner, session)
    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")  # timeout: promoted to _late_snapshots
    state.fail_worker_pending(owner, session, WorkerNotConnectedError(owner.value))

    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []


async def test_periodic_snapshot_timeout_does_not_clear_final_snapshot_hold() -> None:
    # Regression for the cross-window clear (issue #891 review): a PERIODIC snapshot
    # and a stop-flow FINAL snapshot share the SnapshotCommand type, but only the
    # final one holds the stop at (stopped, stopped, assigned). The exact 3-step
    # interleaving must NOT let a timed-out periodic's late result clear the hold:
    #
    #   1. A periodic snapshot of running server S on worker W times out. Running-id
    #      snapshots take no worker reservation, so nothing serializes what follows.
    #   2. The user stops S; the stop flow holds the row, then dispatches the FINAL
    #      snapshot (final=True), which also times out and HOLDS the assignment.
    #   3. The periodic's late TRANSFER_FAILED arrives — it must clear NOTHING (only
    #      the final snapshot is tracked); the final's own late result clears.
    sink = _RecordingLateSnapshotSink()
    # Just past the expiry margin, so both snapshots are sent before they time
    # out: a budget inside the margin is dropped unsent (issue #3305).
    timeout = EXPIRY_MARGIN_SECONDS + 0.2
    harness = _Harness(command_timeout=timeout)
    harness.state = ControlPlaneState(late_snapshot_sink=sink)
    harness.control_plane = GrpcControlPlane(
        harness.state, clock=harness.clock, timeout_seconds=timeout
    )
    try:
        stub = await harness.start()
        call = await _registered_call(harness, stub)
        worker = WorkerId(_WORKER)

        # Step 1: a PERIODIC snapshot (not final) of S on W times out. The worker
        # never answers, so dispatch raises and discards its future.
        with pytest.raises(CommandTimedOutError):
            await harness.control_plane.dispatch(
                worker_id=worker,
                server_id=_SERVER,
                command=SnapshotCommand(transfer_url="u", transfer_token="t"),
            )
        periodic_cmd = (await call.read()).api_command.command_id

        # Step 2: the stop flow dispatches the FINAL snapshot of S on W; it too
        # times out and HOLDS the assignment.
        with pytest.raises(CommandTimedOutError):
            await harness.control_plane.dispatch(
                worker_id=worker,
                server_id=_SERVER,
                command=SnapshotCommand(
                    transfer_url="u", transfer_token="t", final=True
                ),
            )
        final_cmd = (await call.read()).api_command.command_id

        # Step 3a: the PERIODIC command's late result arrives. It was never tracked
        # (only the final snapshot is), so it must clear NOTHING.
        await harness.state.resolve(
            periodic_cmd, worker, _failed_transfer_result(), received_at=_T0
        )
        assert sink.calls == []

        # Step 3b: the FINAL snapshot's own late result clears the held assignment.
        await harness.state.resolve(
            final_cmd, worker, _failed_transfer_result(), received_at=_T0
        )
        assert sink.calls == [
            (
                _SERVER,
                worker.value,
                CommandResultCode.TRANSFER_FAILED,
                "transfer_failed",
            )
        ]

        await call.done_writing()
    finally:
        await harness.stop()


async def test_cancelled_final_snapshot_dispatch_clears_on_late_result() -> None:
    # The CANCELLATION-held window (issue #901): a client disconnect cancels the
    # HTTP-request task at the stop flow's final-snapshot await. The lifecycle
    # holds the assignment exactly like the timeout case, so the cancelled
    # dispatch must discard its pending future the same way — promoting the
    # snapshot record — so the worker's late result is recognised as a held
    # final-snapshot result and clears the assignment immediately, instead of
    # being dropped on the matched path and waiting out the grace arm.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    control_plane = GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=5.0)
    worker = WorkerId(_WORKER)
    queue = state.open_session(worker, 1)

    task = asyncio.create_task(
        control_plane.dispatch(
            worker_id=worker,
            server_id=_SERVER,
            command=SnapshotCommand(transfer_url="u", transfer_token="t", final=True),
        )
    )
    # Once the command is on the outbound queue, dispatch is parked awaiting the
    # result future (queue.put on the unbounded queue never suspends).
    command_id = (await queue.get()).api_command.command_id
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The owning worker's late result clears the held assignment via the sink.
    await state.resolve(command_id, worker, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == [
        (_SERVER, worker.value, CommandResultCode.TRANSFER_FAILED, "transfer_failed")
    ]


async def test_cancelled_periodic_snapshot_dispatch_leaves_no_late_record() -> None:
    # Round-2 scoping of #898 carried over to the cancellation window: only the
    # stop-flow FINAL snapshot promotes a record. A cancelled PERIODIC snapshot
    # dispatch is simply forgotten — its late result clears nothing.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    control_plane = GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=5.0)
    worker = WorkerId(_WORKER)
    queue = state.open_session(worker, 1)

    task = asyncio.create_task(
        control_plane.dispatch(
            worker_id=worker,
            server_id=_SERVER,
            command=SnapshotCommand(transfer_url="u", transfer_token="t"),
        )
    )
    command_id = (await queue.get()).api_command.command_id
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await state.resolve(command_id, worker, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []


async def test_cancelled_fire_and_forget_logger_discards_pending_entry() -> None:
    # The fire-and-forget symmetry of the #901 cancellation arm (issue #1791):
    # the detached logger task parked on the result future is cancelled (process
    # shutdown). It must discard its correlation entry on the way out, like
    # dispatch does, so _pending stays bounded. White-box on _pending /
    # _background_tasks: a lingering non-snapshot entry has no behavioral
    # surface — map boundedness IS the observable — and the shutdown scenario
    # is precisely "the holder of the private task set cancels the task".
    state = ControlPlaneState()
    control_plane = GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=5.0)
    worker = WorkerId(_WORKER)
    queue = state.open_session(worker, 1)

    await control_plane.dispatch_fire_and_forget(
        worker_id=worker,
        server_id=_SERVER,
        command=TunnelDialCommand(endpoint="relay:443", token="t", tls_ca_pem="ca"),
    )
    command_id = (await queue.get()).api_command.command_id
    (task,) = control_plane._background_tasks
    # queue.put/get on a non-empty unbounded queue never suspend, so the logger
    # task has not started yet; yield once so it parks on the result future —
    # cancelling a never-started task would skip its except arm entirely.
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert command_id not in state._pending


@pytest.mark.parametrize(
    ("message", "logged"),
    [
        ("a" * 1024, "a" * 1024),
        ("a" * 1025, "a" * 1024 + "…[truncated]"),
    ],
    ids=["at-the-cap", "over-the-cap"],
)
async def test_fire_and_forget_failure_log_caps_the_error_message(
    caplog: pytest.LogCaptureFixture, message: str, logged: str
) -> None:
    # The Worker's message can quote caller-controlled text and be as large as a
    # control-plane message; the WARN carries at most 1,024 characters of it, with
    # the Worker's truncation marker (issue #3363).
    state = ControlPlaneState()
    control_plane = GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=5.0)
    worker = WorkerId(_WORKER)
    queue = state.open_session(worker, 1)

    await control_plane.dispatch_fire_and_forget(
        worker_id=worker,
        server_id=_SERVER,
        command=TunnelDialCommand(endpoint="relay:443", token="t", tls_ca_pem="ca"),
    )
    command_id = (await queue.get()).api_command.command_id
    (task,) = control_plane._background_tasks
    failed = pb.CommandResult(
        success=False,
        error=pb.CommandError(code=pb.COMMAND_ERROR_CODE_INTERNAL, message=message),
    )
    with caplog.at_level(logging.WARNING):
        await state.resolve(command_id, worker, failed, received_at=_T0)
        await task

    (record,) = [
        r for r in caplog.records if r.getMessage() == "fire-and-forget command failed"
    ]
    assert record.__dict__["error"] == logged


async def test_reconnect_sweeps_promoted_late_snapshot_from_prior_session() -> None:
    # A snapshot dispatch TIMED OUT (promoted to _late_snapshots), then the worker
    # reconnected on a NEW session WITHOUT a clean teardown of the old one (so the
    # session-guarded fail_worker_pending never swept it). The superseding session's
    # open_session must drop the stale promoted record (issue #891 nit): the old
    # upload died with its ctx, so no late result will arrive to consume it.
    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)
    session_a = 1
    session_b = 2

    state.open_session(owner, session_a)
    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")  # timeout: promoted to _late_snapshots

    # The reconnect supersedes session A without a clean teardown.
    state.open_session(owner, session_b)

    # A spurious later result for the old command routes nowhere — the record is gone.
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []


class _DownLateSnapshotSink(_RecordingLateSnapshotSink):
    """Records each clear call, failing every one as a database outage."""

    async def clear_held_assignment_on_late_snapshot(
        self,
        *,
        server_id: str,
        worker_id: str,
        code: CommandResultCode,
        message: str | None,
        transfer_failure_reason: TransferFailureReason,
        received_at: dt.datetime,
        retry: bool = False,
        hold: dt.datetime | None = None,
    ) -> None:
        await super().clear_held_assignment_on_late_snapshot(
            server_id=server_id,
            worker_id=worker_id,
            code=code,
            message=message,
            transfer_failure_reason=transfer_failure_reason,
            received_at=received_at,
        )
        raise ConnectionRefusedError("connect call failed")


async def test_reconnect_sweeps_a_late_snapshot_whose_release_is_held() -> None:
    # A late result's release failed with an outage, so its record is kept for
    # the servicer's held retry (issue #4023). The hold ends with the session, so
    # the superseding session's open_session drops the record too: a result for
    # the old command routes nowhere after it.
    sink = _DownLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)
    state.open_session(owner, 1)
    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")
    with pytest.raises(ConnectionRefusedError):
        await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)

    state.open_session(owner, 2)
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)

    assert len(sink.calls) == 1


class _SupersededDuringWriteSink(_RecordingLateSnapshotSink):
    """A newer session of the Worker opens while each release is written."""

    def __init__(
        self, state: ControlPlaneState, owner: WorkerId, error: type[Exception] | None
    ) -> None:
        super().__init__()
        self._state = state
        self._owner = owner
        self._error = error

    async def clear_held_assignment_on_late_snapshot(
        self,
        *,
        server_id: str,
        worker_id: str,
        code: CommandResultCode,
        message: str | None,
        transfer_failure_reason: TransferFailureReason,
        received_at: dt.datetime,
        retry: bool = False,
        hold: dt.datetime | None = None,
    ) -> None:
        await super().clear_held_assignment_on_late_snapshot(
            server_id=server_id,
            worker_id=worker_id,
            code=code,
            message=message,
            transfer_failure_reason=transfer_failure_reason,
            received_at=received_at,
        )
        self._state.open_session(self._owner, 2)
        if self._error is not None:
            raise self._error("scripted write failure")


@pytest.mark.parametrize("error", [None, RuntimeError], ids=["committed", "failed"])
async def test_a_release_written_while_a_newer_session_opens_ends_as_written(
    error: type[Exception] | None,
) -> None:
    # A superseding session's open_session can sweep a late result's record
    # while its release is being written (issue #4023). The write then ends as
    # it would have without the sweep, a committed release returning and a
    # failed one raising its own error, and the record stays gone.
    state = ControlPlaneState()
    owner = WorkerId(_WORKER)
    sink = _SupersededDuringWriteSink(state, owner, error)
    state.set_late_snapshot_sink(sink)
    state.open_session(owner, 1)
    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")

    if error is None:
        await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    else:
        with pytest.raises(error):
            await state.resolve(
                "cmd-1", owner, _failed_transfer_result(), received_at=_T0
            )
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)

    assert len(sink.calls) == 1


async def test_register_ack_echoes_correlation_id_and_sets_sent_at(
    harness: _Harness,
) -> None:
    """RegisterAck echoes the Register's correlation_id and populates sent_at
    (issue #2002, NFR-OBS-1)."""

    stub = await harness.start()
    call = stub.Session(metadata=_auth())
    reg = pb.WorkerMessage(
        correlation_id="trace-register-42",
        register=pb.Register(
            worker_id=_WORKER,
            worker_version="1.0.0",
            capabilities=pb.WorkerCapabilities(
                drivers=[pb.EXECUTION_DRIVER_KIND_CONTAINER]
            ),
        ),
    )
    await call.write(reg)
    ack_msg = await call.read()

    assert ack_msg.correlation_id == "trace-register-42"
    assert ack_msg.HasField("sent_at")
    assert ack_msg.sent_at.seconds > 0
    await call.done_writing()


async def test_dispatched_command_carries_sent_at(harness: _Harness) -> None:
    """Every dispatched ApiMessage populates sent_at from the injected clock
    (issue #2002, issue #2166)."""

    stub = await harness.start()
    call = await _registered_call(harness, stub)
    expected = Timestamp()
    expected.FromDatetime(_T0)

    async def worker_echo() -> None:
        msg = await call.read()
        assert msg.HasField("sent_at")
        assert msg.sent_at == expected
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    echo = asyncio.ensure_future(worker_echo())
    await harness.control_plane.dispatch(
        worker_id=WorkerId(_WORKER),
        server_id=str(uuid.uuid4()),
        command=ServerCommandCommand(line="list"),
    )
    await echo
    await call.done_writing()


# ---------------------------------------------------------------------------
# Reconnect-race defense-in-depth: StaleSessionError (issue #1694)
# ---------------------------------------------------------------------------


async def test_open_session_refuses_a_stale_token_after_a_newer_open() -> None:
    """open_session(W, 2) then open_session(W, 1) raises StaleSessionError;
    outbound_for(W) still returns session-2's queue (issue #1694)."""

    state = ControlPlaneState()
    worker = WorkerId(_WORKER)

    queue_2 = state.open_session(worker, 2)
    with pytest.raises(StaleSessionError):
        state.open_session(worker, 1)

    # The current outbound queue must still be the one from session 2.
    assert state.outbound_for(worker) is queue_2


async def test_open_session_refuses_a_stale_token_after_close() -> None:
    """open_session(W, 2), close(W, q2), then open_session(W, 1) still refuses.

    The high-water mark is monotonic: closing a session does not reset it, so a
    stale session arriving after the current one closed is still rejected.
    """

    state = ControlPlaneState()
    worker = WorkerId(_WORKER)

    queue_2 = state.open_session(worker, 2)
    state.close_session(worker, queue_2)

    with pytest.raises(StaleSessionError):
        state.open_session(worker, 1)


# ---------------------------------------------------------------------------
# Stale queued command skip (issue #1697)
# ---------------------------------------------------------------------------


async def test_timed_out_dispatch_message_is_stale() -> None:
    """A command whose dispatch timed out has no pending entry; discard_if_stale
    returns True for it and False for a live pending command (issue #1697)."""

    state = ControlPlaneState()
    worker = WorkerId(_WORKER)
    state.open_session(worker, 1)

    # A live pending command is NOT stale.
    future = state.register_pending("live-cmd", worker)
    assert state.discard_if_stale("live-cmd") is False
    assert not future.done()

    # A timed-out command (discarded pending) IS stale.
    state.register_pending("stale-cmd", worker)
    state.discard_pending("stale-cmd")
    assert state.discard_if_stale("stale-cmd") is True


async def test_stale_queued_commands_are_not_replayed_on_resume() -> None:
    """After timed-out commands accrue in the outbound queue, the worker's first
    received message must be the live command — stale ones are skipped at send
    time by the Session generator (issue #1697).

    The scenario: a stalled worker reader causes messages to pile up in the
    outbound asyncio.Queue. When the Session generator resumes dequeuing, it must
    skip stale messages (those whose pending entry was discarded on timeout).
    """

    harness = _Harness(command_timeout=5.0)
    try:
        stub = await harness.start()
        call = await _registered_call(harness, stub)
        worker = WorkerId(_WORKER)
        queue = harness.state.outbound_for(worker)
        assert queue is not None

        # Simulate 3 timed-out commands: manually enqueue messages and discard
        # their pending entries. All operations are synchronous (no awaits
        # between put_nowait and discard_pending), so the Session generator
        # does not get a scheduling slot to dequeue them between the two steps.
        for i in range(3):
            cmd_id = f"stale-{i}"
            harness.state.register_pending(cmd_id, worker)
            api_cmd = pb.ApiCommand(
                command_id=cmd_id,
                server_id="s",
                server_command=pb.ServerCommand(line="stale"),
            )
            msg = pb.ApiMessage(correlation_id=cmd_id, api_command=api_cmd)
            queue.put_nowait(msg)
            harness.state.discard_pending(cmd_id)

        # Now dispatch a live command whose result the worker answers.
        async def worker_read_and_answer() -> str:
            msg = await call.read()
            await call.write(
                pb.WorkerMessage(
                    correlation_id=msg.api_command.command_id,
                    command_result=pb.CommandResult(success=True),
                )
            )
            line: str = msg.api_command.server_command.line
            return line

        echo = asyncio.ensure_future(worker_read_and_answer())
        result = await harness.control_plane.dispatch(
            worker_id=worker,
            server_id=str(uuid.uuid4()),
            command=ServerCommandCommand(line="live"),
        )
        received_line = await echo

        # The worker must see the live command first, not a stale one.
        assert received_line == "live"
        assert result.success
        await call.done_writing()
    finally:
        await harness.stop()


# ---------------------------------------------------------------------------
# Cancel-to-discard window: resolve consumes final-snapshot result (issue #1996)
# ---------------------------------------------------------------------------


async def test_resolve_on_cancelled_future_fires_late_snapshot_sink() -> None:
    """Core regression (issue #1996): future.cancel() then resolve() must still
    route the result through the late-snapshot sink so the held assignment clears."""

    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    future = state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    future.cancel()
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)

    assert sink.calls == [
        (_SERVER, owner.value, CommandResultCode.TRANSFER_FAILED, "transfer_failed")
    ]


async def test_resolve_on_cancelled_future_with_success_result() -> None:
    """Same cancel-to-discard window with a SUCCESS result: the sink sees
    code=OK (issue #1996)."""

    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    future = state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    future.cancel()
    await state.resolve("cmd-1", owner, pb.CommandResult(success=True), received_at=_T0)

    assert sink.calls == [(_SERVER, owner.value, CommandResultCode.OK, None)]


async def test_dispatch_cancel_resolve_before_discard_fires_sink() -> None:
    """Integration-shaped: dispatch, cancel task, resolve before the cancelled
    task's discard_pending runs (issue #1996)."""

    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    control_plane = GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=5.0)
    worker = WorkerId(_WORKER)
    queue = state.open_session(worker, 1)

    task = asyncio.create_task(
        control_plane.dispatch(
            worker_id=worker,
            server_id=_SERVER,
            command=SnapshotCommand(transfer_url="u", transfer_token="t", final=True),
        )
    )
    command_id = (await queue.get()).api_command.command_id
    task.cancel()
    # Resolve BEFORE the cancelled task is awaited (discard_pending has not run).
    await state.resolve(command_id, worker, _failed_transfer_result(), received_at=_T0)
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sink.calls == [
        (_SERVER, worker.value, CommandResultCode.TRANSFER_FAILED, "transfer_failed")
    ]


async def test_resolve_cancelled_periodic_snapshot_does_not_fire_sink() -> None:
    """Scoping guard: a cancelled PERIODIC snapshot (no snapshot_server_id) must
    NOT route through the sink (issue #1996)."""

    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    # Periodic snapshot: no snapshot_server_id.
    future = state.register_pending("cmd-1", owner)
    future.cancel()
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)

    assert sink.calls == []


async def test_discard_pending_after_cancelled_resolve_finds_nothing() -> None:
    """No double-fire: after resolve consumed the cancelled future's snapshot
    record, a subsequent discard_pending is a no-op (issue #1996)."""

    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    owner = WorkerId(_WORKER)

    future = state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    future.cancel()
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == [
        (_SERVER, owner.value, CommandResultCode.TRANSFER_FAILED, "transfer_failed")
    ]

    # discard_pending after resolve already consumed the entry — no double-fire.
    state.discard_pending("cmd-1")
    assert sink.calls == [
        (_SERVER, owner.value, CommandResultCode.TRANSFER_FAILED, "transfer_failed")
    ]


async def test_skipped_stale_final_snapshot_drops_late_record() -> None:
    """discard_if_stale for a timed-out final snapshot also cleans up the
    promoted _late_snapshots record (issue #1697)."""

    sink = _RecordingLateSnapshotSink()
    state = ControlPlaneState(late_snapshot_sink=sink)
    worker = WorkerId(_WORKER)
    state.open_session(worker, 1)

    state.register_pending("cmd-1", worker, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-1")  # timeout: promoted to _late_snapshots

    # The Session loop would call discard_if_stale when it dequeues the message.
    assert state.discard_if_stale("cmd-1") is True

    # The late-snapshot record must have been cleaned up — a late result routes
    # nowhere.
    await state.resolve("cmd-1", worker, _failed_transfer_result(), received_at=_T0)
    assert sink.calls == []


async def test_final_snapshot_outstanding_until_no_result_can_follow() -> None:
    # Issue #3491: a server's stop convergence stays in flight while a final
    # snapshot of it awaits a result, whether its caller still waits or abandoned
    # it. The record ends exactly when no result can follow any more.
    state = ControlPlaneState()
    owner = WorkerId(_WORKER)
    state.open_session(owner, 1)

    state.register_pending("periodic", owner)  # untracked: not a final snapshot
    assert not state.final_snapshot_outstanding(_SERVER)

    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    assert state.final_snapshot_outstanding(_SERVER)  # caller waiting
    assert not state.final_snapshot_outstanding("another-server")
    state.discard_pending("cmd-1")
    assert state.final_snapshot_outstanding(_SERVER)  # abandoned, may report late
    assert state.discard_if_stale("cmd-1")
    assert not state.final_snapshot_outstanding(_SERVER)  # dropped unsent

    state.register_pending("cmd-2", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-2")
    state.fail_worker_pending(owner, 1, RuntimeError("session ended"))
    assert not state.final_snapshot_outstanding(_SERVER)  # session gone


async def test_final_snapshot_outstanding_ends_when_its_result_is_consumed() -> None:
    state = ControlPlaneState()
    owner = WorkerId(_WORKER)

    state.register_pending("cmd-1", owner, snapshot_server_id=_SERVER)
    await state.resolve("cmd-1", owner, _failed_transfer_result(), received_at=_T0)
    assert not state.final_snapshot_outstanding(_SERVER)

    state.register_pending("cmd-2", owner, snapshot_server_id=_SERVER)
    state.discard_pending("cmd-2")
    await state.resolve(
        "cmd-2", owner, _failed_transfer_result(), received_at=_T0
    )  # late result
    assert not state.final_snapshot_outstanding(_SERVER)


async def test_reconnect_retires_the_superseded_sessions_commands() -> None:
    # Issue #3491: a final snapshot still in flight when a reconnect replaces its
    # session can never be answered. It must fail now, like a disconnect, and its
    # record must not survive to be promoted when its caller later gives up, or it
    # would count as outstanding for as long as the new session lives.
    state = ControlPlaneState()
    owner = WorkerId(_WORKER)
    state.open_session(owner, 1)
    old = state.register_pending("old", owner, snapshot_server_id=_SERVER)

    state.open_session(owner, 2)

    assert isinstance(old.exception(), WorkerNotConnectedError)
    assert not state.final_snapshot_outstanding(_SERVER)
    state.discard_pending("old")  # the old caller's timeout or cancellation
    assert not state.final_snapshot_outstanding(_SERVER)
    # The new session's own final snapshot keeps counting.
    state.register_pending("new", owner, snapshot_server_id=_SERVER)
    assert state.final_snapshot_outstanding(_SERVER)


async def test_dispatch_superseded_by_a_reconnect_raises_session_ended() -> None:
    # The other retire path (issue #3781): a reconnect retires the commands the
    # prior session still awaited. They may have reached the Worker and run, so
    # the dispatch fails as SessionEndedError, not as never-connected.
    state = ControlPlaneState()
    control_plane = GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=5.0)
    worker = WorkerId(_WORKER)
    queue = state.open_session(worker, 1)
    task = asyncio.create_task(
        control_plane.dispatch(
            worker_id=worker,
            server_id=_SERVER,
            command=ServerCommandCommand(line="list"),
        )
    )
    await queue.get()  # the command is on the old session's stream

    state.open_session(worker, 2)

    with pytest.raises(SessionEndedError):
        await asyncio.wait_for(task, timeout=2.0)


# ---------------------------------------------------------------------------
# Command expiry (issue #3305)
# ---------------------------------------------------------------------------


def _queued_command(command_id: str) -> pb.ApiMessage:
    return pb.ApiMessage(
        correlation_id=command_id,
        api_command=pb.ApiCommand(
            command_id=command_id,
            server_id=_SERVER,
            restart=pb.RestartServer(),
        ),
    )


async def test_a_sent_command_carries_its_dispatch_budget_minus_the_margin(
    harness: _Harness,
) -> None:
    # The Worker answers EXPIRED instead of running a command still waiting when
    # this runs out, so it must end before the API stops waiting for the result.
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    dispatch = asyncio.ensure_future(
        harness.control_plane.dispatch(
            worker_id=WorkerId(_WORKER),
            server_id=_SERVER,
            command=ServerCommandCommand(line="list"),
            timeout_override=20.0,
        )
    )

    msg = await call.read()
    await call.write(
        pb.WorkerMessage(
            correlation_id=msg.api_command.command_id,
            command_result=pb.CommandResult(success=True),
        )
    )
    await dispatch

    assert msg.api_command.HasField("expires_after")
    expires_after = msg.api_command.expires_after.ToTimedelta().total_seconds()
    assert 0 < expires_after <= 20.0 - EXPIRY_MARGIN_SECONDS
    await call.done_writing()


async def test_the_stamp_is_the_budget_left_when_the_command_is_sent() -> None:
    # A command can sit in the outbound queue (a stalled Worker reader, #1697), and
    # that wait comes out of its budget: the Worker gets what is LEFT of it.
    state = ControlPlaneState()
    owner = WorkerId(_WORKER)
    state.open_session(owner, 1)
    state.register_pending("cmd-1", owner, budget=20.0)
    msg = _queued_command("cmd-1")

    await asyncio.sleep(0.3)

    assert state.stamp_expiry(msg)
    expires_after = msg.api_command.expires_after.ToTimedelta().total_seconds()
    assert 0 < expires_after <= 20.0 - EXPIRY_MARGIN_SECONDS - 0.3


def _stamp_at_frozen_loop_time(
    state: ControlPlaneState, msg: pb.ApiMessage, budget: float
) -> bool:
    """Register ``msg`` with ``budget`` and stamp it, the loop clock held at 100.0.

    A frozen clock makes the remainder exact up to float error: it is
    ``budget - EXPIRY_MARGIN_SECONDS``, with no time passing in between.
    """

    loop = asyncio.get_running_loop()
    loop.time = lambda: 100.0  # type: ignore[method-assign]
    try:
        state.register_pending(msg.correlation_id, WorkerId(_WORKER), budget=budget)
        return state.stamp_expiry(msg)
    finally:
        del loop.time


async def test_a_sub_microsecond_remainder_is_stamped_not_the_no_expiry_zero() -> None:
    # A Duration of zero means "never expires" to the Worker, so a remainder that
    # is positive must reach it as a positive Duration. Rounded to microseconds,
    # this one (about 400 ns) encoded as that zero (issue #3305).
    state = ControlPlaneState()
    state.open_session(WorkerId(_WORKER), 1)
    msg = _queued_command("cmd-1")

    assert _stamp_at_frozen_loop_time(state, msg, 1.0000004)

    expires_after = msg.api_command.expires_after
    assert expires_after.seconds == 0
    assert 0 < expires_after.nanos <= 400


async def test_a_sub_nanosecond_remainder_is_dropped_unsent() -> None:
    # Positive, but less than the 1 ns the Duration can carry: it would encode as
    # the no-expiry zero, so the command is dropped as stale with its entry.
    state = ControlPlaneState()
    state.open_session(WorkerId(_WORKER), 1)
    msg = _queued_command("cmd-1")

    assert not _stamp_at_frozen_loop_time(state, msg, 1.0000000004)

    assert state.discard_if_stale("cmd-1")


async def test_a_command_with_no_budget_left_is_dropped_unsent(
    harness: _Harness,
) -> None:
    # A budget at or below the margin would expire on the Worker before it could
    # answer in time, so the command is dropped as stale instead of being sent.
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    worker = WorkerId(_WORKER)

    with pytest.raises(CommandTimedOutError):
        await harness.control_plane.dispatch(
            worker_id=worker,
            server_id=_SERVER,
            command=ServerCommandCommand(line="too late"),
            timeout_override=EXPIRY_MARGIN_SECONDS / 2,
        )

    async def worker_read_and_answer() -> str:
        msg = await call.read()
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )
        line: str = msg.api_command.server_command.line
        return line

    echo = asyncio.ensure_future(worker_read_and_answer())
    await harness.control_plane.dispatch(
        worker_id=worker, server_id=_SERVER, command=ServerCommandCommand(line="live")
    )
    assert await echo == "live"
    await call.done_writing()


async def test_a_final_snapshot_is_never_stamped_and_runs_late() -> None:
    # A final snapshot is the stop's last capture of the world, and nothing
    # retries it once it settles (lifecycle.py ``_final_snapshot``): an EXPIRED one
    # would release the hold with the progression since the last periodic snapshot
    # lost. So it carries no expiry and still runs after its caller gave up (a
    # long wait for a slot of the Worker-wide cap), and its late result releases
    # the hold as before. A periodic snapshot keeps its stamp.
    sink = _RecordingLateSnapshotSink()
    # Past the margin, so the stamp a non-exempt snapshot would get is non-zero.
    timeout = EXPIRY_MARGIN_SECONDS + 0.2
    harness = _Harness(command_timeout=timeout)
    harness.state = ControlPlaneState(late_snapshot_sink=sink)
    harness.control_plane = GrpcControlPlane(
        harness.state, clock=harness.clock, timeout_seconds=timeout
    )
    try:
        stub = await harness.start()
        call = await _registered_call(harness, stub)
        worker = WorkerId(_WORKER)
        snapshot = SnapshotCommand(transfer_url="u", transfer_token="t")

        periodic = asyncio.ensure_future(
            harness.control_plane.dispatch(
                worker_id=worker, server_id=_SERVER, command=snapshot
            )
        )
        periodic_msg = await call.read()
        await call.write(
            pb.WorkerMessage(
                correlation_id=periodic_msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )
        await periodic
        assert periodic_msg.api_command.HasField("expires_after")

        with pytest.raises(CommandTimedOutError):
            await harness.control_plane.dispatch(
                worker_id=worker,
                server_id=_SERVER,
                command=SnapshotCommand(
                    transfer_url="u", transfer_token="t", final=True
                ),
            )
        final_msg = await call.read()
        assert not final_msg.api_command.HasField("expires_after")

        # The capture completes after the caller timed out: the hold is released.
        await harness.state.resolve(
            final_msg.api_command.command_id,
            worker,
            pb.CommandResult(success=True),
            received_at=_T0,
        )
        assert sink.calls == [(_SERVER, worker.value, CommandResultCode.OK, None)]
        assert not harness.state.final_snapshot_outstanding(_SERVER)
        await call.done_writing()
    finally:
        await harness.stop()


async def test_a_fire_and_forget_command_carries_no_expiry(
    harness: _Harness,
) -> None:
    # Nothing waits for a fire-and-forget result, so there is no budget to stamp: a
    # TunnelDial, an OpenBedrockTunnel, a CloseBedrockTunnel or a
    # ReclaimDeletedServer (issue #3679) never expires.
    stub = await harness.start()
    call = await _registered_call(harness, stub)
    commands: list[Command] = [
        TunnelDialCommand(endpoint="relay:1", token="t", tls_ca_pem=""),
        OpenBedrockTunnelCommand(
            relay_endpoint="relay:2", bedrock_port=19132, token="t", tls_ca_pem=""
        ),
        CloseBedrockTunnelCommand(),
        ReclaimDeletedServerCommand(),
    ]

    sent = []
    for command in commands:
        await harness.control_plane.dispatch_fire_and_forget(
            worker_id=WorkerId(_WORKER), server_id=_SERVER, command=command
        )
        msg = await call.read()
        sent.append(msg.api_command.WhichOneof("command"))
        assert not msg.api_command.HasField("expires_after")
        await call.write(
            pb.WorkerMessage(
                correlation_id=msg.api_command.command_id,
                command_result=pb.CommandResult(success=True),
            )
        )

    assert sent == [
        "tunnel_dial",
        "open_bedrock_tunnel",
        "close_bedrock_tunnel",
        "reclaim_deleted_server",
    ]
    await call.done_writing()


async def test_a_late_result_never_resolves_a_later_dispatch() -> None:
    # Pin: every dispatch has its own command id, so a timed-out start's late
    # answer cannot be credited to the next start for the same server.
    state = ControlPlaneState()
    worker = WorkerId(_WORKER)
    queue = state.open_session(worker, 1)
    control_plane = GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=0.05)
    command = StartServerCommand(
        driver=DriverKind.CONTAINER, jar_relpath="server.jar", minecraft_version="1.21"
    )
    with pytest.raises(CommandTimedOutError):
        await control_plane.dispatch(
            worker_id=worker, server_id=_SERVER, command=command
        )
    first = queue.get_nowait()

    second = asyncio.ensure_future(
        control_plane.dispatch(
            worker_id=worker, server_id=_SERVER, command=command, timeout_override=5.0
        )
    )
    await asyncio.sleep(0)
    later = queue.get_nowait()
    await state.resolve(
        first.correlation_id, worker, pb.CommandResult(success=True), received_at=_T0
    )
    await asyncio.sleep(0)
    assert not second.done()

    await state.resolve(
        later.correlation_id,
        worker,
        pb.CommandResult(
            success=False,
            error=pb.CommandError(code=pb.COMMAND_ERROR_CODE_INVALID_STATE),
        ),
        received_at=_T0,
    )
    assert (await second).code is CommandResultCode.INVALID_STATE
