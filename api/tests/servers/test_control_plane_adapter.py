"""Tests for the servers control-plane adapter's data-plane URL building.

The adapter must address the data-plane endpoint for a ``(community, server)``
scope and hand the Worker the URL + the shared credential as the transfer token.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from mc_server_dashboard_api.config import ControlSettings
from mc_server_dashboard_api.fleet.adapters.control_plane import (
    ControlPlaneState,
    GrpcControlPlane,
)
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.domain.control_plane import (
    EXPIRY_MARGIN_SECONDS,
    Command,
    CommandResult,
    CommandResultCode,
    CommandTimedOutError,
    EditFileCommand,
    HydrateCommand,
    LaunchMode,
    ListFilesCommand,
    ReadFileCommand,
    SessionEndedError,
    SnapshotCommand,
    StartServerCommand,
    WorkerNotConnectedError,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    ControlPlane as FleetControlPlane,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    FileAccessReason as FleetFileAccessReason,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    FileEntry as FleetFileEntry,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    FileEntryKind as FleetFileEntryKind,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    FileListing as FleetFileListing,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    TransferFailureReason as FleetTransferFailureReason,
)
from mc_server_dashboard_api.fleet.domain.value_objects import HostResources
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters.control_plane import (
    FleetControlPlaneAdapter,
)
from mc_server_dashboard_api.servers.domain.committed_resources import (
    CommittedResources,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandStatus,
    NoWorkerState,
    PinnedWorkerState,
    UnavailableWorkerState,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    FileAccessReason as OutcomeFileAccessReason,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    TransferFailureReason as OutcomeTransferFailureReason,
)
from mc_server_dashboard_api.servers.domain.file_store import FileEntryKind
from mc_server_dashboard_api.servers.domain.store_generation import StoreStamp
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    ServerId,
    ServerType,
    WorkerId,
)
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from tests.fleet.fakes import FakeClock, make_worker, register_rebuilt

_T0 = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_TIMEOUT = dt.timedelta(seconds=30)


class _CapturingFleetControlPlane(FleetControlPlane):
    def __init__(self, *, result: CommandResult | None = None) -> None:
        self.last: Command | None = None
        self.last_timeout_override: float | None = None
        self._result = result or CommandResult(code=CommandResultCode.OK)

    async def dispatch(
        self,
        *,
        worker_id: FleetWorkerId,
        server_id: str,
        command: Command,
        timeout_override: float | None = None,
    ) -> CommandResult:
        self.last = command
        self.last_timeout_override = timeout_override
        return self._result


def _adapter(fleet: FleetControlPlane) -> FleetControlPlaneAdapter:
    # A real (empty) registry rather than None: a snapshot dispatch records the Worker's
    # declared held generation. These tests register no Worker, and recording against an
    # unregistered Worker is silently ignored.
    return FleetControlPlaneAdapter(
        registry=InMemoryWorkerRegistry(
            clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT
        ),
        control_plane=fleet,
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
    )


async def test_hydrate_builds_working_set_url_and_token() -> None:
    fleet = _CapturingFleetControlPlane()
    adapter = _adapter(fleet)
    community = uuid.uuid4()
    server = uuid.uuid4()

    outcome = await adapter.hydrate(
        worker_id=WorkerId(uuid.uuid4()),
        community_id=CommunityId(community),
        server_id=ServerId(server),
    )

    assert outcome.success
    assert isinstance(fleet.last, HydrateCommand)
    assert fleet.last.transfer_url == (
        f"https://api.example/api/data-plane/communities/{community}"
        f"/servers/{server}/working-set"
    )
    assert fleet.last.transfer_token == "shhh"


@pytest.mark.parametrize("said", [True, False, None])
async def test_hydrate_outcome_carries_whether_its_swap_began(
    said: bool | None,
) -> None:
    # The re-sent start reads it to put back its awaiting_hydrate mark.
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(
            code=CommandResultCode.TRANSFER_FAILED, message="x", swap_began=said
        )
    )

    outcome = await _adapter(fleet).hydrate(
        worker_id=WorkerId(uuid.uuid4()),
        community_id=CommunityId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
    )

    assert (outcome.status, outcome.swap_began) == (CommandStatus.TRANSFER_FAILED, said)


@pytest.mark.parametrize(
    ("dispatch", "said", "read"),
    [
        # The start answers a member-name refusal with its reason.
        (
            "hydrate",
            FleetTransferFailureReason.MEMBER_NAME_REFUSED,
            OutcomeTransferFailureReason.MEMBER_NAME_REFUSED,
        ),
        # A snapshot refused over corrupt region files is recorded on the server.
        (
            "snapshot",
            FleetTransferFailureReason.WORKING_SET_CORRUPT,
            OutcomeTransferFailureReason.WORKING_SET_CORRUPT,
        ),
    ],
)
async def test_transfer_outcome_carries_its_named_transfer_failure(
    dispatch: str,
    said: FleetTransferFailureReason,
    read: OutcomeTransferFailureReason,
) -> None:
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(
            code=CommandResultCode.TRANSFER_FAILED,
            message="x",
            transfer_failure_reason=said,
        )
    )

    outcome = await getattr(_adapter(fleet), dispatch)(
        worker_id=WorkerId(uuid.uuid4()),
        community_id=CommunityId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
    )

    assert outcome.transfer_failure_reason is read


async def test_hydrate_carries_the_hydrate_timeout_override() -> None:
    # The start's hydrate phase dispatches with the longer hydrate budget so a
    # large-world pull does not time out under the general command deadline.
    fleet = _CapturingFleetControlPlane()
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]  # unused by hydrate
        control_plane=fleet,
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
        hydrate_timeout_seconds=600,
    )

    await adapter.hydrate(
        worker_id=WorkerId(uuid.uuid4()),
        community_id=CommunityId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
    )

    assert fleet.last_timeout_override == 600


async def test_a_hydrate_handed_what_is_left_of_its_budget_dispatches_with_it() -> None:
    # A start's wait for the Worker's uploads spends the hydrate budget too, and hands
    # the hydrate the rest.
    fleet = _CapturingFleetControlPlane()
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]  # unused by hydrate
        control_plane=fleet,
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
        hydrate_timeout_seconds=600,
    )

    await adapter.hydrate(
        worker_id=WorkerId(uuid.uuid4()),
        community_id=CommunityId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        timeout_seconds=150,
    )

    assert adapter.hydrate_timeout_seconds() == 600
    assert fleet.last_timeout_override == 150


def test_an_adapter_built_without_a_hydrate_budget_has_none_to_give() -> None:
    # The late-snapshot sink's and the snapshot cadence's adapters never hydrate, so
    # they are built without a budget; asking one for it is a wiring error, not a start
    # that waits no time at all.
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]  # unused here
        control_plane=_CapturingFleetControlPlane(),
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
    )

    with pytest.raises(RuntimeError, match="without a hydrate budget"):
        adapter.hydrate_timeout_seconds()


def test_the_command_expiry_margin_is_the_fleets() -> None:
    # A start whose wait leaves the hydrate no more than this sends none: the fleet
    # would drop it unsent.
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]  # unused here
        control_plane=_CapturingFleetControlPlane(),
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
    )

    assert adapter.command_expiry_margin_seconds() == EXPIRY_MARGIN_SECONDS


async def test_snapshot_carries_the_snapshot_timeout_override() -> None:
    # The stop's final snapshot dispatches with the longer snapshot budget so a
    # large-world upload does not time out under the general command deadline, which
    # would hold the assignment until the late answer or the reconciler's stale-stop
    # arm.
    fleet = _CapturingFleetControlPlane()
    adapter = FleetControlPlaneAdapter(
        # A success forgets the held entry it declared nothing for.
        registry=InMemoryWorkerRegistry(
            clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT
        ),
        control_plane=fleet,
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
        snapshot_timeout_seconds=600,
    )

    await adapter.snapshot(
        worker_id=WorkerId(uuid.uuid4()),
        community_id=CommunityId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
    )

    assert fleet.last_timeout_override == 600


async def test_stop_carries_the_stop_timeout_override() -> None:
    # The graceful stop's worker round-trip dispatches with the longer stop budget, so
    # the Worker's save and its stop escalation do not time out under the general
    # command deadline and answer 503 for a stop the Worker completes.
    fleet = _CapturingFleetControlPlane()
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]  # unused by stop
        control_plane=fleet,
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
        stop_timeout_seconds=600,
    )

    await adapter.stop(
        worker_id=WorkerId(uuid.uuid4()), server_id=ServerId(uuid.uuid4())
    )

    assert fleet.last_timeout_override == 600


async def test_restart_carries_the_restart_timeout_override() -> None:
    # The restart runs the same graceful stop leg as a stop (flush + stop escalation)
    # and then relaunches, all inside one dispatch, so it carries its own budget rather
    # than the general command deadline.
    fleet = _CapturingFleetControlPlane()
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]  # unused by restart
        control_plane=fleet,
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
        stop_timeout_seconds=600,
        restart_timeout_seconds=630,
    )

    await adapter.restart(
        worker_id=WorkerId(uuid.uuid4()), server_id=ServerId(uuid.uuid4())
    )

    assert fleet.last_timeout_override == 630


class _DeadlineFleetControlPlane(FleetControlPlane):
    """Answer after ``worker_seconds`` of Worker time, against the dispatch deadline.

    Applies the deadline rule ``GrpcControlPlane.dispatch`` uses — the override
    when one is given, else the default command budget — in virtual time, so a
    restart's multi-minute stop leg is exercised without sleeping. The real
    deadline is pinned in tests/fleet/test_control_plane.py.
    """

    def __init__(self, *, default_timeout: float, worker_seconds: float) -> None:
        self._default_timeout = default_timeout
        self._worker_seconds = worker_seconds

    async def dispatch(
        self,
        *,
        worker_id: FleetWorkerId,
        server_id: str,
        command: Command,
        timeout_override: float | None = None,
    ) -> CommandResult:
        timeout = (
            self._default_timeout if timeout_override is None else timeout_override
        )
        if self._worker_seconds >= timeout:
            raise CommandTimedOutError("cmd-1")
        return CommandResult(code=CommandResultCode.OK)


async def test_restart_with_a_full_flush_completes_within_the_wired_budget() -> None:
    # A restart runs the pre-stop flush and may run the stop escalation after it, which
    # can take far longer than the 30 s command budget. Wired with the stock settings, a
    # 250 s stop leg still resolves with the Worker's answer.
    control = ControlSettings()
    fleet = _DeadlineFleetControlPlane(
        default_timeout=control.command_timeout_seconds,
        worker_seconds=250 + 10,  # a long stop leg + a relaunch
    )
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]  # unused by restart
        control_plane=fleet,
        restart_timeout_seconds=control.restart_timeout_seconds,
    )

    outcome = await adapter.restart(
        worker_id=WorkerId(uuid.uuid4()), server_id=ServerId(uuid.uuid4())
    )

    assert outcome.success


async def test_non_budgeted_commands_use_the_default_timeout() -> None:
    # Only the hydrate/snapshot/stop/restart dispatches override the deadline;
    # every other command stays on the default command timeout (override is None).
    fleet = _CapturingFleetControlPlane()
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]
        control_plane=fleet,
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
        hydrate_timeout_seconds=600,
        snapshot_timeout_seconds=600,
        stop_timeout_seconds=600,
        restart_timeout_seconds=630,
    )

    await adapter.command(
        worker_id=WorkerId(uuid.uuid4()), server_id=ServerId(uuid.uuid4()), line="list"
    )

    assert fleet.last_timeout_override is None


async def test_snapshot_builds_snapshot_url() -> None:
    fleet = _CapturingFleetControlPlane()
    adapter = _adapter(fleet)
    community = uuid.uuid4()
    server = uuid.uuid4()

    await adapter.snapshot(
        worker_id=WorkerId(uuid.uuid4()),
        community_id=CommunityId(community),
        server_id=ServerId(server),
    )

    assert isinstance(fleet.last, SnapshotCommand)
    assert fleet.last.transfer_url == (
        f"https://api.example/api/data-plane/communities/{community}"
        f"/servers/{server}/snapshot"
    )


class _RaisingFleetControlPlane(FleetControlPlane):
    """A fleet control plane whose dispatch always raises a given exception, so
    the adapter's error -> WorkerUnavailableError mapping can be tested directly."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def dispatch(
        self,
        *,
        worker_id: FleetWorkerId,
        server_id: str,
        command: Command,
        timeout_override: float | None = None,
    ) -> CommandResult:
        raise self._exc


async def test_timeout_maps_to_worker_unavailable_with_upload_may_be_live() -> None:
    # A CommandTimedOutError means the worker session is healthy and the transfer may
    # still be uploading (only the API future was abandoned): the final-stop snapshot
    # must HOLD the assignment, so the flag is True. Lifecycle tests only hand-mimic
    # this mapping, so it is asserted on the adapter here.
    fleet = _RaisingFleetControlPlane(CommandTimedOutError("dispatch timed out"))
    adapter = _adapter(fleet)

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await adapter.snapshot(
            worker_id=WorkerId(uuid.uuid4()),
            community_id=CommunityId(uuid.uuid4()),
            server_id=ServerId(uuid.uuid4()),
        )
    assert excinfo.value.upload_may_be_live is True


async def test_disconnect_maps_to_worker_unavailable_without_upload_may_be_live() -> (
    None
):
    # A WorkerNotConnectedError means the worker is gone and the upload died with its
    # context: the flag is False.
    fleet = _RaisingFleetControlPlane(WorkerNotConnectedError("worker gone"))
    adapter = _adapter(fleet)

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await adapter.snapshot(
            worker_id=WorkerId(uuid.uuid4()),
            community_id=CommunityId(uuid.uuid4()),
            server_id=ServerId(uuid.uuid4()),
        )
    assert excinfo.value.upload_may_be_live is False
    # Never queued: the command did not run.
    assert excinfo.value.session_ended_in_flight is False


async def test_timeout_does_not_flag_a_session_ended_in_flight() -> None:
    fleet = _RaisingFleetControlPlane(CommandTimedOutError("dispatch timed out"))
    adapter = _adapter(fleet)

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await adapter.command(
            worker_id=WorkerId(uuid.uuid4()),
            server_id=ServerId(uuid.uuid4()),
            line="say hi",
        )
    assert excinfo.value.session_ended_in_flight is False


async def test_session_ended_in_flight_is_flagged_and_releases_the_upload() -> None:
    # The session ended while the command awaited its answer, so the command may have
    # run. That is a disconnect all the same: the upload died with the session's
    # context, so ``upload_may_be_live`` stays False.
    fleet = _RaisingFleetControlPlane(SessionEndedError("worker gone"))
    adapter = _adapter(fleet)

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await adapter.command(
            worker_id=WorkerId(uuid.uuid4()),
            server_id=ServerId(uuid.uuid4()),
            line="say hi",
        )
    assert excinfo.value.session_ended_in_flight is True
    assert excinfo.value.upload_may_be_live is False


@pytest.mark.parametrize(
    ("fleet_error", "worker_state"),
    [
        (WorkerNotConnectedError("worker gone"), UnavailableWorkerState.NOT_CONNECTED),
        (SessionEndedError("worker gone"), UnavailableWorkerState.NOT_CONNECTED),
        (
            CommandTimedOutError("dispatch timed out"),
            UnavailableWorkerState.NO_ANSWER,
        ),
    ],
)
async def test_unavailable_names_the_worker_state(
    fleet_error: Exception, worker_state: UnavailableWorkerState
) -> None:
    # The lifecycle routes tell the client whether the Worker is not connected or did
    # not answer in time. The cause is named here, where it is still known; the transfer
    # flags above are not that answer.
    adapter = _adapter(_RaisingFleetControlPlane(fleet_error))

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await adapter.stop(
            worker_id=WorkerId(uuid.uuid4()), server_id=ServerId(uuid.uuid4())
        )
    assert excinfo.value.worker_state is worker_state


@pytest.mark.parametrize(
    ("base_url", "credential"), [(None, "shhh"), ("https://api.example", None)]
)
async def test_missing_data_plane_config_names_no_worker_state(
    base_url: str | None, credential: str | None
) -> None:
    # A data-plane setting the API lacks says nothing about the Worker, so no Worker
    # state is named.
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]
        control_plane=_CapturingFleetControlPlane(),
        data_plane_base_url=base_url,
        worker_credential=credential,
    )

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await adapter.hydrate(
            worker_id=WorkerId(uuid.uuid4()),
            community_id=CommunityId(uuid.uuid4()),
            server_id=ServerId(uuid.uuid4()),
        )
    assert excinfo.value.worker_state is None


async def test_read_file_dispatches_and_carries_bytes() -> None:
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(code=CommandResultCode.OK, file_content=b"\x00bytes")
    )
    adapter = _adapter(fleet)

    outcome = await adapter.read_file(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        rel_path="server.properties",
    )
    assert isinstance(fleet.last, ReadFileCommand)
    assert fleet.last.path == "server.properties"
    assert outcome.success
    assert outcome.file_content == b"\x00bytes"


async def test_edit_file_dispatches_content() -> None:
    fleet = _CapturingFleetControlPlane()
    adapter = _adapter(fleet)

    await adapter.edit_file(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        rel_path="ops.json",
        content=b"[]",
    )
    assert isinstance(fleet.last, EditFileCommand)
    assert fleet.last.path == "ops.json"
    assert fleet.last.content == b"[]"


async def test_list_files_dispatches_and_carries_listing() -> None:
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(
            code=CommandResultCode.OK,
            file_listing=FleetFileListing(
                entries=(
                    FleetFileEntry(
                        name="config.yml", kind=FleetFileEntryKind.FILE, size=12
                    ),
                    FleetFileEntry(
                        name="data", kind=FleetFileEntryKind.DIRECTORY, size=0
                    ),
                    FleetFileEntry(
                        name="link", kind=FleetFileEntryKind.SYMLINK, size=4
                    ),
                    FleetFileEntry(name="fifo", kind=FleetFileEntryKind.OTHER, size=0),
                    # The Worker escapes a name that is not UTF-8.
                    FleetFileEntry(
                        name="a\x7fffb.dat", kind=FleetFileEntryKind.FILE, size=1
                    ),
                ),
                truncated=True,
            ),
        )
    )
    adapter = _adapter(fleet)

    outcome = await adapter.list_files(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        rel_path="plugins",
    )
    assert isinstance(fleet.last, ListFilesCommand)
    assert fleet.last.path == "plugins"
    assert outcome.success
    assert outcome.listing is not None
    assert outcome.listing.truncated is True
    assert [(e.name, e.kind, e.size) for e in outcome.listing.entries] == [
        ("config.yml", FileEntryKind.FILE, 12),
        ("data", FileEntryKind.DIRECTORY, 0),
        ("link", FileEntryKind.SYMLINK, 4),
        ("fifo", FileEntryKind.OTHER, 0),
        ("a\udcffb.dat", FileEntryKind.FILE, 1),
    ]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        (CommandResultCode.PORT_CONFLICT, CommandStatus.PORT_CONFLICT),
        (CommandResultCode.IMAGE_MISSING, CommandStatus.IMAGE_MISSING),
        # server.properties is not a regular file or is too large.
        (
            CommandResultCode.SERVER_PROPERTIES_UNREADABLE,
            CommandStatus.SERVER_PROPERTIES_UNREADABLE,
        ),
        # The start outwaited its budget before it started.
        (CommandResultCode.EXPIRED, CommandStatus.EXPIRED),
        # The Worker's backend did not answer the start.
        (CommandResultCode.UNAVAILABLE, CommandStatus.UNAVAILABLE),
        # The start's working set is torn.
        (CommandResultCode.WORKING_SET_TORN, CommandStatus.WORKING_SET_TORN),
    ],
)
async def test_sanitized_start_failure_maps_to_status(
    code: CommandResultCode, status: CommandStatus
) -> None:
    # The Worker's sanitized start-failure codes carry through the fleet result code to
    # the servers-side outcome status.
    fleet = _CapturingFleetControlPlane(result=CommandResult(code=code, message="x"))
    adapter = _adapter(fleet)

    outcome = await adapter.start(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        server_type=ServerType.VANILLA,
        jar_relpath="server.jar",
        minecraft_version="1.21",
        memory_limit_bytes=0,
        cpu_millis=0,
    )
    assert outcome.status is status


async def test_refused_server_properties_on_a_console_command_maps_to_status() -> None:
    # The RCON open read a server.properties the Worker refused.
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(
            code=CommandResultCode.SERVER_PROPERTIES_UNREADABLE, message="x"
        )
    )
    adapter = _adapter(fleet)

    outcome = await adapter.command(
        worker_id=WorkerId(uuid.uuid4()), server_id=ServerId(uuid.uuid4()), line="list"
    )
    assert outcome.status is CommandStatus.SERVER_PROPERTIES_UNREADABLE


async def test_dropped_console_command_maps_to_status() -> None:
    # RCON dropped the console command without replying; the Worker's dedicated code
    # carries through to the servers-side status.
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(code=CommandResultCode.COMMAND_DROPPED, message="x")
    )
    adapter = _adapter(fleet)

    outcome = await adapter.command(
        worker_id=WorkerId(uuid.uuid4()), server_id=ServerId(uuid.uuid4()), line="list"
    )
    assert outcome.status is CommandStatus.COMMAND_DROPPED


@pytest.mark.parametrize(
    ("server_type", "launch_mode"),
    [
        (ServerType.FORGE, LaunchMode.FORGE_ARGSFILE),
        (ServerType.NEOFORGE, LaunchMode.NEOFORGE_ARGSFILE),
        (ServerType.VANILLA, LaunchMode.JAR),
        (ServerType.PAPER, LaunchMode.JAR),
        (ServerType.FABRIC, LaunchMode.JAR),
    ],
)
async def test_start_maps_server_type_to_launch_mode(
    server_type: ServerType, launch_mode: LaunchMode
) -> None:
    # Forge launches via the supervised installer + args file; every other type via the
    # JAR launch.
    fleet = _CapturingFleetControlPlane()
    adapter = _adapter(fleet)

    await adapter.start(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        server_type=server_type,
        jar_relpath="server.jar",
        minecraft_version="1.21",
        memory_limit_bytes=0,
        cpu_millis=0,
    )

    assert isinstance(fleet.last, StartServerCommand)
    assert fleet.last.launch_mode is launch_mode


async def test_start_threads_memory_limit_bytes_to_the_command() -> None:
    # The per-server memory limit is carried straight through onto the fleet
    # StartServerCommand in bytes; the adapter does not reinterpret it.
    fleet = _CapturingFleetControlPlane()
    adapter = _adapter(fleet)

    await adapter.start(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        server_type=ServerType.VANILLA,
        jar_relpath="server.jar",
        minecraft_version="1.21",
        memory_limit_bytes=4096 * 1024 * 1024,
        cpu_millis=0,
    )

    assert isinstance(fleet.last, StartServerCommand)
    assert fleet.last.memory_limit_bytes == 4096 * 1024 * 1024


async def test_start_threads_cpu_millis_to_the_command() -> None:
    # The per-server CPU allocation is carried straight through onto the fleet
    # StartServerCommand in millicores; the adapter does not reinterpret it.
    fleet = _CapturingFleetControlPlane()
    adapter = _adapter(fleet)

    await adapter.start(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        server_type=ServerType.VANILLA,
        jar_relpath="server.jar",
        minecraft_version="1.21",
        memory_limit_bytes=0,
        cpu_millis=2000,
    )

    assert isinstance(fleet.last, StartServerCommand)
    assert fleet.last.cpu_millis == 2000


async def test_file_access_denied_maps_to_status() -> None:
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(code=CommandResultCode.FILE_ACCESS_DENIED, message="nope")
    )
    adapter = _adapter(fleet)

    outcome = await adapter.read_file(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        rel_path="../escape",
    )
    assert outcome.status is CommandStatus.FILE_ACCESS_DENIED
    assert outcome.message == "nope"
    # The default (unrefined) reason rides through as UNSPECIFIED.
    assert outcome.file_access_reason is OutcomeFileAccessReason.UNSPECIFIED


@pytest.mark.parametrize(
    ("fleet_reason", "outcome_reason"),
    [
        (
            FleetFileAccessReason.IS_A_DIRECTORY,
            OutcomeFileAccessReason.IS_A_DIRECTORY,
        ),
        (
            FleetFileAccessReason.NOT_A_DIRECTORY,
            OutcomeFileAccessReason.NOT_A_DIRECTORY,
        ),
        (
            FleetFileAccessReason.SYMLINK_REFUSED,
            OutcomeFileAccessReason.SYMLINK_REFUSED,
        ),
        (
            FleetFileAccessReason.PAYLOAD_TOO_LARGE,
            OutcomeFileAccessReason.PAYLOAD_TOO_LARGE,
        ),
    ],
)
async def test_file_access_reason_maps_through_seam(
    fleet_reason: FleetFileAccessReason, outcome_reason: OutcomeFileAccessReason
) -> None:
    fleet = _CapturingFleetControlPlane(
        result=CommandResult(
            code=CommandResultCode.FILE_ACCESS_DENIED,
            message="nope",
            file_access_reason=fleet_reason,
        )
    )
    adapter = _adapter(fleet)

    outcome = await adapter.read_file(
        worker_id=WorkerId(uuid.uuid4()),
        server_id=ServerId(uuid.uuid4()),
        rel_path="config",
    )
    assert outcome.status is CommandStatus.FILE_ACCESS_DENIED
    assert outcome.file_access_reason is outcome_reason


async def test_hydrate_without_base_url_is_worker_unavailable() -> None:
    fleet = _CapturingFleetControlPlane()
    adapter = FleetControlPlaneAdapter(
        registry=None,  # type: ignore[arg-type]
        control_plane=fleet,
        data_plane_base_url=None,
        worker_credential="shhh",
    )
    # The diagnostic names BOTH settings that can supply the URL.
    with pytest.raises(
        WorkerUnavailableError,
        match=r"neither server\.data_plane_base_url nor server\.public_base_url",
    ):
        await adapter.hydrate(
            worker_id=WorkerId(uuid.uuid4()),
            community_id=CommunityId(uuid.uuid4()),
            server_id=ServerId(uuid.uuid4()),
        )


def _registry_adapter(
    registry: InMemoryWorkerRegistry,
) -> FleetControlPlaneAdapter:
    return FleetControlPlaneAdapter(
        registry=registry,
        control_plane=_CapturingFleetControlPlane(),
    )


def test_is_worker_connected_true_for_online_worker() -> None:
    worker_uuid = uuid.uuid4()
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))

    adapter = _registry_adapter(registry)

    assert adapter.is_worker_connected(worker_id=WorkerId(worker_uuid)) is True


def test_is_worker_connected_true_for_draining_worker() -> None:
    worker_uuid = uuid.uuid4()
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))
    registry.set_draining(FleetWorkerId(str(worker_uuid)), True)

    adapter = _registry_adapter(registry)

    assert adapter.is_worker_connected(worker_id=WorkerId(worker_uuid)) is True


def test_is_worker_connected_false_for_unknown_worker() -> None:
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)

    adapter = _registry_adapter(registry)

    assert adapter.is_worker_connected(worker_id=WorkerId(uuid.uuid4())) is False


def test_is_worker_connected_false_for_offline_worker() -> None:
    worker_uuid = uuid.uuid4()
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    session = registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))

    registry.mark_disconnected(FleetWorkerId(str(worker_uuid)), session)

    adapter = _registry_adapter(registry)

    assert adapter.is_worker_connected(worker_id=WorkerId(worker_uuid)) is False


def test_worker_offline_since_is_the_registry_disconnect_instant() -> None:
    worker_uuid = uuid.uuid4()
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    session = registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))
    ended = _T0 + dt.timedelta(seconds=5)
    clock.set(ended)
    registry.mark_disconnected(FleetWorkerId(str(worker_uuid)), session)
    clock.set(ended + dt.timedelta(minutes=5))

    adapter = _registry_adapter(registry)

    assert adapter.worker_offline_since(worker_id=WorkerId(worker_uuid)) == ended


def test_worker_offline_since_is_none_for_a_connected_worker() -> None:
    worker_uuid = uuid.uuid4()
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))

    adapter = _registry_adapter(registry)

    assert adapter.worker_offline_since(worker_id=WorkerId(worker_uuid)) is None


def test_worker_offline_since_is_none_for_an_unknown_worker() -> None:
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)

    adapter = _registry_adapter(registry)

    assert adapter.worker_offline_since(worker_id=WorkerId(uuid.uuid4())) is None


def test_held_generation_reflects_reported_servers() -> None:
    worker_uuid = uuid.uuid4()
    server_uuid = uuid.uuid4()
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    registry.register(
        make_worker(worker_id=str(worker_uuid), at=_T0),
        held_servers={str(server_uuid): 7},
    )

    adapter = _registry_adapter(registry)

    assert (
        adapter.held_generation(
            worker_id=WorkerId(worker_uuid), server_id=ServerId(server_uuid)
        )
        == 7
    )
    assert (
        adapter.held_generation(
            worker_id=WorkerId(worker_uuid), server_id=ServerId(uuid.uuid4())
        )
        is None
    )


def test_record_held_generation_is_read_back_by_held_generation() -> None:
    # A server placed AFTER the Worker registered is absent from the registration
    # advertisement, so it reads back as None. Recording the generation a
    # hydrate/snapshot established makes it visible through the SAME seam the
    # skip-hydrate and short-grace decisions read, with the UUID -> wire-string bridging
    # applied on both sides.
    worker_uuid = uuid.uuid4()
    server_uuid = uuid.uuid4()
    clock = FakeClock(_T0)
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))
    adapter = _registry_adapter(registry)
    worker_id = WorkerId(worker_uuid)
    server_id = ServerId(server_uuid)
    assert adapter.held_generation(worker_id=worker_id, server_id=server_id) is None

    adapter.record_held_generation(
        worker_id=worker_id, server_id=server_id, generation=4
    )

    assert adapter.held_generation(worker_id=worker_id, server_id=server_id) == 4
    assert adapter.holds_fresh_working_set(
        worker_id=worker_id, server_id=server_id, store=StoreStamp(4)
    )


_HELD_WORKER = uuid.uuid4()


@pytest.mark.parametrize(
    ("held", "store", "registered_again", "skips"),
    [
        (5, StoreStamp(5), False, True),
        (5, StoreStamp(4), False, True),
        (4, StoreStamp(5, str(_HELD_WORKER), 4), False, True),
        (None, StoreStamp(0), False, False),
        (None, StoreStamp(5, str(_HELD_WORKER), 4), False, False),
        (4, StoreStamp(5, str(uuid.uuid4()), 4), False, False),
        (4, StoreStamp(5, "api-edit", 4), False, False),
        (4, StoreStamp(5, str(_HELD_WORKER)), False, False),
        (3, StoreStamp(5, str(_HELD_WORKER), 4), False, False),
        (4, StoreStamp(6), False, False),
        (4, StoreStamp(5, str(_HELD_WORKER), 4), True, False),
    ],
    ids=[
        "held-at-store",
        "held-past-store",
        "own-publish-from-held",
        "nothing-held",
        "nothing-held-own-publish",
        "another-workers-publish",
        "api-sentinel",
        "no-base",
        "base-is-not-held",
        "stale",
        "own-publish-from-advertised",
    ],
)
def test_holds_fresh_working_set_skips_only_for_the_workers_own_publish_from_its_held_generation(  # noqa: E501
    held: int | None, store: StoreStamp, registered_again: bool, skips: bool
) -> None:
    # The skip-hydrate predicate the reconciler reuses for its short grace, read through
    # the real registry. A held generation at least the store's skips. One below it
    # skips only when the store's stamp says this Worker published the store's
    # generation from it: a lost publish response, whose scratch is the tree it packed,
    # or newer. Only an entry the API recorded in the Worker's current registration
    # takes that: one the Worker advertised as it registered again may name a tree a
    # power loss left older than what it packed.
    server_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    worker = make_worker(worker_id=str(_HELD_WORKER), at=_T0)
    registry.register(worker)
    adapter = _registry_adapter(registry)
    if held is not None:
        adapter.record_held_generation(
            worker_id=WorkerId(_HELD_WORKER),
            server_id=ServerId(server_uuid),
            generation=held,
        )
    if registered_again:
        assert held is not None
        registry.register(worker, held_servers={str(server_uuid): held})

    assert (
        adapter.holds_fresh_working_set(
            worker_id=WorkerId(_HELD_WORKER),
            server_id=ServerId(server_uuid),
            store=store,
        )
        is skips
    )


# A 4 GiB host: 4096 MiB capacity, reserve max(1024, 410) = 1024 -> 3072 usable.
_4GIB = HostResources(cpu_cores=4, memory_bytes=4 * 1024 * 1024 * 1024)
_8GIB = HostResources(cpu_cores=4, memory_bytes=8 * 1024 * 1024 * 1024)


def _commit_memory(
    registry: InMemoryWorkerRegistry, worker_uuid: uuid.UUID, memory_mb: int
) -> None:
    # Seed committed memory registry-side: a confirmed assignment carries its declared
    # memory, which the placement gate reads from the registry rather than from the DB
    # committed_by_worker snapshot.
    fleet_id = FleetWorkerId(str(worker_uuid))
    server_id = str(uuid.uuid4())
    registry.reserve(fleet_id, server_id, memory_mb)
    registry.increment_assignment(fleet_id, server_id)


async def test_place_excludes_worker_over_committed_on_memory() -> None:
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), resources=_4GIB, at=_T0)
    )
    _commit_memory(registry, worker_uuid, 2048)
    adapter = _registry_adapter(registry)

    # Committed 2048 + request 2048 = 4096 > 3072 usable -> excluded.
    chosen = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=2048,
        committed_by_worker={},
    )

    assert chosen is NoWorkerState.INSUFFICIENT_MEMORY


async def test_place_admits_worker_with_memory_room() -> None:
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), resources=_4GIB, at=_T0)
    )
    _commit_memory(registry, worker_uuid, 512)
    adapter = _registry_adapter(registry)

    # Committed 512 + request 2048 = 2560 <= 3072 usable -> fits.
    chosen = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=2048,
        committed_by_worker={},
    )

    assert chosen == WorkerId(worker_uuid)


async def test_place_unset_request_memory_is_not_gated() -> None:
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), resources=_4GIB, at=_T0)
    )
    _commit_memory(registry, worker_uuid, 4096)
    adapter = _registry_adapter(registry)

    chosen = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=None,
        committed_by_worker={},
    )

    assert chosen == WorkerId(worker_uuid)


async def test_place_cpu_tie_break_still_uses_db_committed() -> None:
    # Committed CPU is folded from the DB committed_by_worker snapshot as the soft
    # tie-break: with two equally-loaded, memory-eligible workers the one carrying less
    # declared CPU wins.
    worker_a = uuid.uuid4()
    worker_b = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_a), resources=_4GIB, at=_T0)
    )
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_b), resources=_4GIB, at=_T0)
    )
    adapter = _registry_adapter(registry)

    chosen = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=512,
        committed_by_worker={
            WorkerId(worker_a): CommittedResources(cpu_millis=3000),
            WorkerId(worker_b): CommittedResources(cpu_millis=1000),
        },
    )

    assert chosen == WorkerId(worker_b)


async def test_place_reserves_so_second_placement_sees_the_last_count_slot() -> None:
    # Two placements against a worker with a single capacity slot: the first reserves it
    # at decision time, so the second sees the slot taken and gets no eligible worker.
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), max_servers=1, at=_T0)
    )
    adapter = _registry_adapter(registry)

    first = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=None,
        committed_by_worker={},
    )
    second = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=None,
        committed_by_worker={},
    )

    assert first == WorkerId(worker_uuid)
    assert second is NoWorkerState.AT_SERVER_CAP


async def test_place_reservation_folds_memory_into_the_gate() -> None:
    # The reserved server's declared memory counts against the next placement's memory
    # gate, so two memory-heavy starts cannot both take the last memory slot. 4 GiB host
    # -> 3072 usable; a 2048 reservation leaves 1024 for the next request.
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), resources=_4GIB, at=_T0)
    )
    adapter = _registry_adapter(registry)

    first = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=2048,
        committed_by_worker={},
    )
    # 2048 reserved + 2048 requested = 4096 > 3072 usable -> excluded.
    second = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=2048,
        committed_by_worker={},
    )

    assert first == WorkerId(worker_uuid)
    assert second is NoWorkerState.INSUFFICIENT_MEMORY


async def test_place_memory_gate_survives_confirm_between_snapshot_and_place() -> None:
    # B reads its DB committed-memory snapshot one await before placing; A then commits
    # AND confirms, popping A's reserved memory. The gate reads committed memory from
    # the registry, in B's sync section, so A's confirmed 2048 is counted and B is
    # excluded though its snapshot misses A.
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), resources=_4GIB, at=_T0)
    )
    adapter = _registry_adapter(registry)

    # B's stale committed-memory snapshot (taken before A's commit): empty.
    b_committed_snapshot: dict[WorkerId, CommittedResources] = {}

    # A places, commits, and confirms — A's 2048 moves reserved -> committed.
    a_server = ServerId(uuid.uuid4())
    chosen_a = await adapter.place(
        server_id=a_server,
        memory_limit_mb=2048,
        committed_by_worker={},
    )
    assert chosen_a == WorkerId(worker_uuid)
    adapter.increment_assignment(worker_id=WorkerId(worker_uuid), server_id=a_server)

    # B now places with its stale snapshot; the gate must still see A's 2048.
    # 2048 committed + 2048 requested = 4096 > 3072 usable -> excluded.
    chosen_b = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=2048,
        committed_by_worker=b_committed_snapshot,
    )

    assert chosen_b is NoWorkerState.INSUFFICIENT_MEMORY


@pytest.mark.parametrize(
    ("fleet", "expected"),
    [
        # No Worker, or only one whose session is gone.
        ([], "not_connected"),
        (["offline"], "not_connected"),
        (["offline", "draining"], "draining"),
        (["draining", "server_cap", "large_server_cap"], "at_server_cap"),
        (["memory"], "insufficient_memory"),
        # A lower memory limit would place it on the Worker with a free slot.
        (["server_cap", "memory"], "insufficient_memory"),
        # A stop would free a slot, but the server fits no host here, even an idle one.
        (["server_cap"], "insufficient_memory"),
        (["server_cap", "draining_large"], "insufficient_memory"),
    ],
)
async def test_place_names_why_no_worker_can_take_the_server(
    fleet: list[str], expected: str
) -> None:
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    for state in fleet:
        worker = uuid.uuid4()
        session = register_rebuilt(
            registry,
            make_worker(
                worker_id=str(worker),
                max_servers=1 if state.endswith("server_cap") else 4,
                resources=_8GIB if "large" in state else _4GIB,
                at=_T0,
            ),
        )
        if state == "offline":
            registry.mark_disconnected(FleetWorkerId(str(worker)), session)
        elif state.startswith("draining"):
            registry.set_draining(FleetWorkerId(str(worker)), True)
        elif state.endswith("server_cap"):
            _commit_memory(registry, worker, 0)
    adapter = _registry_adapter(registry)

    # 4096 MiB never fits the 3072 usable of a 4 GiB host. It fits an 8 GiB one.
    chosen = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=4096,
        committed_by_worker={},
    )

    assert isinstance(chosen, NoWorkerState)
    assert chosen.value == expected


def _load(registry: InMemoryWorkerRegistry, worker_uuid: uuid.UUID) -> tuple[int, int]:
    """The Worker's placement load and its reserved memory."""

    fleet_id = FleetWorkerId(str(worker_uuid))
    snapshot = registry.get(fleet_id)
    assert snapshot is not None
    return snapshot.assigned_count, registry.reserved_memory_mb(fleet_id)


async def test_place_reserves_the_pinned_worker_over_the_automatic_choice() -> None:
    # Automatic placement takes the least-loaded Worker, here the idle one, which is
    # also the preferred one; the pin takes the busier one, and reserves it as
    # automatic placement would.
    pinned = uuid.uuid4()
    idle = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(registry, make_worker(worker_id=str(pinned), at=_T0))
    register_rebuilt(registry, make_worker(worker_id=str(idle), at=_T0))
    _commit_memory(registry, pinned, 512)
    adapter = _registry_adapter(registry)

    chosen = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=1024,
        committed_by_worker={},
        pinned_worker_id=WorkerId(pinned),
        preferred_worker_id=WorkerId(idle),
    )

    assert chosen == WorkerId(pinned)
    assert _load(registry, pinned) == (2, 1024)
    assert _load(registry, idle) == (0, 0)


@pytest.mark.parametrize(
    ("pin_state", "expected"),
    [
        ("unregistered", PinnedWorkerState.NOT_CONNECTED),
        ("offline", PinnedWorkerState.NOT_CONNECTED),
        ("draining", PinnedWorkerState.DRAINING),
        ("server_cap", PinnedWorkerState.FULL),
        ("memory", PinnedWorkerState.FULL),
    ],
)
async def test_place_refuses_a_pinned_worker_that_cannot_take_the_server(
    pin_state: str, expected: PinnedWorkerState
) -> None:
    # Another Worker could take the server, but a pinned server is placed only on
    # its own (strict pin): the refusal names why, and nothing is reserved.
    pinned = uuid.uuid4()
    other = uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    register_rebuilt(registry, make_worker(worker_id=str(other), at=_T0))
    if pin_state != "unregistered":
        session = register_rebuilt(
            registry,
            make_worker(
                worker_id=str(pinned),
                max_servers=1 if pin_state == "server_cap" else 4,
                resources=_4GIB,
                at=_T0,
            ),
        )
    if pin_state == "offline":
        registry.mark_disconnected(FleetWorkerId(str(pinned)), session)
    elif pin_state == "draining":
        registry.set_draining(FleetWorkerId(str(pinned)), True)
    elif pin_state == "server_cap":
        _commit_memory(registry, pinned, 0)
    elif pin_state == "memory":
        # 2048 committed + 2048 requested = 4096 > 3072 usable.
        _commit_memory(registry, pinned, 2048)
    before = {
        worker: _load(registry, worker)
        for worker in (pinned, other)
        if registry.get(FleetWorkerId(str(worker))) is not None
    }
    adapter = _registry_adapter(registry)

    chosen = await adapter.place(
        server_id=ServerId(uuid.uuid4()),
        memory_limit_mb=2048,
        committed_by_worker={},
        pinned_worker_id=WorkerId(pinned),
    )

    assert chosen is expected
    assert {worker: _load(registry, worker) for worker in before} == before


# The Worker decides retention and states the result on the CommandResult: a running-id
# snapshot that stamped its generation marker declares that generation, while a
# stopped-id snapshot (which GCs the scratch) and a running-id snapshot whose stamp was
# refused declare nothing. The adapter is the single funnel every snapshot dispatch
# passes through -- periodic tick, on-demand backup, and post-stop final -- so the
# record happens here, synchronously with the outcome and with no await between reading
# the declaration and writing the inventory.


def _snapshot_adapter(
    registry: InMemoryWorkerRegistry, *, held_generation: int | None
) -> FleetControlPlaneAdapter:
    return FleetControlPlaneAdapter(
        registry=registry,
        control_plane=_CapturingFleetControlPlane(
            result=CommandResult(
                code=CommandResultCode.OK, held_generation=held_generation
            )
        ),
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
    )


async def test_snapshot_records_the_generation_the_worker_declared() -> None:
    worker_uuid, server_uuid = uuid.uuid4(), uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))
    adapter = _snapshot_adapter(registry, held_generation=9)
    worker_id, server_id = WorkerId(worker_uuid), ServerId(server_uuid)

    outcome = await adapter.snapshot(
        worker_id=worker_id,
        community_id=CommunityId(uuid.uuid4()),
        server_id=server_id,
    )

    assert outcome.held_generation == 9
    # Read back through the SAME seam the skip-hydrate gate and the reconciler's
    # short held-start grace consult.
    assert adapter.held_generation(worker_id=worker_id, server_id=server_id) == 9


async def test_snapshot_records_nothing_when_the_worker_declared_nothing() -> None:
    # The stopped-id publish: the Worker deleted the scratch right after publishing, so
    # it declares nothing. Recording the published generation here would let a later
    # start read held >= store, skip the hydrate, and boot into a freshly created empty
    # directory.
    worker_uuid, server_uuid = uuid.uuid4(), uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))
    adapter = _snapshot_adapter(registry, held_generation=None)
    worker_id, server_id = WorkerId(worker_uuid), ServerId(server_uuid)

    outcome = await adapter.snapshot(
        worker_id=worker_id,
        community_id=CommunityId(uuid.uuid4()),
        server_id=server_id,
        final=True,
    )

    assert outcome.held_generation is None
    assert adapter.held_generation(worker_id=worker_id, server_id=server_id) is None


@pytest.mark.parametrize(
    ("code", "held_after"),
    [(CommandResultCode.OK, None), (CommandResultCode.TRANSFER_FAILED, 33)],
    ids=["published", "failed"],
)
async def test_a_successful_snapshot_that_declares_nothing_forgets_the_held_entry(
    code: CommandResultCode, held_after: int | None
) -> None:
    # A periodic snapshot of the running server published 33 and kept the scratch. The
    # stop's final snapshot publishes 34 from base 33, and the Worker deletes the
    # scratch, so it declares nothing. The store's stamp records that base, and the
    # same-Worker skip would take the entry of 33 for the lineage of 34, over a scratch
    # that is gone. So the success forgets it. A failed snapshot keeps it: that is the
    # lost-response case, whose Worker still holds the tree it packed.
    worker_uuid, server_uuid = uuid.uuid4(), uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))
    worker_id, server_id = WorkerId(worker_uuid), ServerId(server_uuid)
    community_id = CommunityId(uuid.uuid4())
    await _snapshot_adapter(registry, held_generation=33).snapshot(
        worker_id=worker_id, community_id=community_id, server_id=server_id
    )
    adapter = FleetControlPlaneAdapter(
        registry=registry,
        control_plane=_CapturingFleetControlPlane(result=CommandResult(code=code)),
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
    )

    await adapter.snapshot(
        worker_id=worker_id, community_id=community_id, server_id=server_id, final=True
    )

    assert adapter.held_generation(worker_id=worker_id, server_id=server_id) == (
        held_after
    )


@pytest.mark.parametrize(
    ("recorded", "late_generations"),
    [(False, (5,)), (True, (5, 6))],
    ids=["one-late-since-registration", "two-late-in-a-row"],
)
async def test_a_start_after_late_snapshot_answers_keeps_the_workers_world(
    recorded: bool, late_generations: tuple[int, ...]
) -> None:
    # The Worker holds generation 4: advertised as it registered, or recorded since.
    # Periodic snapshots publish 5 from 4, then 6 from 5, and each answer comes
    # after the API stopped waiting for it. The game plays on past the last one,
    # so the Worker's scratch is newer than the store. A crash recovery, or a start
    # after a failed final save, runs this predicate on the store's stamp, and a
    # hydrate would replace that scratch with the store's older copy.
    worker_uuid, server_uuid = uuid.uuid4(), uuid.uuid4()
    worker_id, server_id = WorkerId(worker_uuid), ServerId(server_uuid)
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    worker = make_worker(worker_id=str(worker_uuid), at=_T0)
    state = ControlPlaneState(registry=registry)
    queue = state.open_session(
        worker.id,
        registry.register(
            worker, held_servers={} if recorded else {str(server_uuid): 4}
        ),
    )
    adapter = FleetControlPlaneAdapter(
        registry=registry,
        control_plane=GrpcControlPlane(state, clock=FakeClock(_T0), timeout_seconds=5),
        data_plane_base_url="https://api.example/",
        worker_credential="shhh",
        snapshot_timeout_seconds=0.05,
    )
    if recorded:
        adapter.record_held_generation(
            worker_id=worker_id, server_id=server_id, generation=4
        )
    for generation in late_generations:
        with pytest.raises(WorkerUnavailableError):
            await adapter.snapshot(
                worker_id=worker_id,
                community_id=CommunityId(uuid.uuid4()),
                server_id=server_id,
            )
        await state.resolve(
            queue.get_nowait().correlation_id,
            worker.id,
            pb.CommandResult(success=True, held_generation=generation),
            received_at=_T0,
        )

    last = late_generations[-1]
    assert adapter.holds_fresh_working_set(
        worker_id=worker_id,
        server_id=server_id,
        store=StoreStamp(last, str(worker_uuid), last - 1, flipped=True),
    )


async def test_a_declaration_on_a_non_snapshot_command_is_not_recorded() -> None:
    # Only a snapshot outcome may refresh the inventory. Every other dispatch shares the
    # same _to_outcome plumbing, so the record must be attached to the snapshot call
    # rather than to the generic dispatch path.
    worker_uuid, server_uuid = uuid.uuid4(), uuid.uuid4()
    registry = InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT)
    registry.register(make_worker(worker_id=str(worker_uuid), at=_T0))
    adapter = _snapshot_adapter(registry, held_generation=9)
    worker_id, server_id = WorkerId(worker_uuid), ServerId(server_uuid)

    await adapter.hydrate(
        worker_id=worker_id,
        community_id=CommunityId(uuid.uuid4()),
        server_id=server_id,
    )

    assert adapter.held_generation(worker_id=worker_id, server_id=server_id) is None
