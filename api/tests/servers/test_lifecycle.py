"""Use-case tests for the server lifecycle (start/stop/restart/RCON, Section 6.5).

Most drive the use cases against in-memory fakes (no DB, no gRPC). A few run the real
fleet registry and control-plane adapter, where the placement reservation is what the
test is about.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.audit.domain.events import AuditEvent, Outcome
from mc_server_dashboard_api.dataplane.api.uploads import SnapshotUploads
from mc_server_dashboard_api.fleet.adapters.control_plane import ControlPlaneState
from mc_server_dashboard_api.fleet.domain.control_plane import (
    Command as FleetCommand,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    CommandResult,
    CommandResultCode,
    CommandTimedOutError,
    WorkerNotConnectedError,
)
from mc_server_dashboard_api.fleet.domain.control_plane import (
    ControlPlane as FleetControlPlane,
)
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters import (
    late_snapshot_result_sink as late_sink_module,
)
from mc_server_dashboard_api.servers.adapters.control_plane import (
    FleetControlPlaneAdapter,
)
from mc_server_dashboard_api.servers.adapters.late_snapshot_result_sink import (
    ServersLateSnapshotResultSink,
)
from mc_server_dashboard_api.servers.adapters.store_generation import (
    StorageGenerationReader,
)
from mc_server_dashboard_api.servers.application.lifecycle import (
    RestartServer,
    SendServerCommand,
    StartServer,
    StopServer,
)
from mc_server_dashboard_api.servers.application.nothing_held import NothingHeld
from mc_server_dashboard_api.servers.application.release_held_server import (
    ReleaseHeldServer,
)
from mc_server_dashboard_api.servers.application.snapshot_scheduler import (
    RunSnapshotCadenceTick,
)
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.stop_dispatch_refusals import (
    StopDispatchRefusals,
)
from mc_server_dashboard_api.servers.application.stop_intents import (
    StopIntentCounter,
)
from mc_server_dashboard_api.servers.application.unannounced_refusals import (
    UnannouncedRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.bedrock_tunnel import NullBedrockTunnelSync
from mc_server_dashboard_api.servers.domain.committed_resources import (
    CommittedResources,
)
from mc_server_dashboard_api.servers.domain.control_plane import (
    MAX_CONSOLE_LINE_BYTES,
    CommandOutcome,
    CommandStatus,
    FileEdit,
    PinnedWorkerState,
    TransferFailureReason,
    UnavailableWorkerState,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import (
    CommandDispatchError,
    EulaNotAcceptedError,
    FinalSnapshotRefusedError,
    InvalidLifecycleTransitionError,
    LifecycleTransitionConflictError,
    NoEligibleWorkerError,
    PinnedWorkerUnavailableError,
    ServerCreationIncompleteError,
    ServerNotFoundError,
    ServerNotRunningError,
)
from mc_server_dashboard_api.servers.domain.jar_provisioner import JarProvisioningError
from mc_server_dashboard_api.servers.domain.server_properties import (
    new_server_properties,
)
from mc_server_dashboard_api.servers.domain.store_generation import StoreStamp
from mc_server_dashboard_api.servers.domain.value_objects import (
    JAR_DELIVERED_CONFIG_FIELD,
    JAR_KEY_CONFIG_FIELD,
    JAR_SOURCE_CONFIG_FIELD,
    CommunityId,
    CrashReason,
    DesiredState,
    FinalSnapshotFailure,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
    WorkingSetCondition,
    WorkingSetConditionReason,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from tests.audit.fakes import RecordingAuditRecorder
from tests.servers.contract_table import worker_message, worker_status
from tests.servers.fakes import (
    CommitAnswerLostUnitOfWork,
    DatabaseOutageError,
    ExitHookUnitOfWork,
    FakeBedrockTunnelSync,
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeJarProvisioner,
    FakeServerRepository,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
    PlacementSequenceControlPlane,
    RefusalExitFailsUnitOfWork,
    RefusalWriteFailsRepository,
    session_ends_as_step_a_exits,
)
from tests.servers.test_reconciler import _GRACE, _reconciler
from tests.servers.test_stop_convergence import _ReleasedThenLost, _Worker

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)


class _OkFleetControlPlane(FleetControlPlane):
    """A fleet control plane that answers every dispatch OK (no Worker, no network).

    Lets the placement-race tests drive the real :class:`FleetControlPlaneAdapter`
    (genuine reserve/confirm/release) while the hydrate/start dispatches succeed without
    a live Worker.
    """

    async def dispatch(
        self,
        *,
        worker_id: FleetWorkerId,
        server_id: str,
        command: FleetCommand,
        timeout_override: float | None = None,
    ) -> CommandResult:
        return CommandResult(code=CommandResultCode.OK)


def _registry_backed_control_plane(registry: object) -> FleetControlPlaneAdapter:
    return FleetControlPlaneAdapter(
        registry=registry,  # type: ignore[arg-type]
        control_plane=_OkFleetControlPlane(),
        data_plane_base_url="http://data-plane.test",
        worker_credential="test-credential",
        hydrate_timeout_seconds=600,
    )


class _RacingServerRepository(FakeServerRepository):
    """Simulates a concurrent transition committing between load and the CAS.

    The use case loads the server (seeing the stale state that passes the in-memory
    transition check), then runs its compare-and-set. This double mutates the *stored*
    row right after the use case reads it, so the CAS sees the row already moved and
    matches no row (the lost-race signal). ``reads`` is the read it waits for: a stop
    reads the row twice, for its community check and then for the load the CAS follows,
    and a start loads it once more in between, before it ensures the JAR.
    """

    def __init__(self, *, winner: Server, reads: int = 1) -> None:
        super().__init__()
        self._winner = winner
        self._reads_left = reads

    async def get_by_id(self, server_id: ServerId) -> Server | None:
        loaded = await super().get_by_id(server_id)
        if loaded is not None:
            self._reads_left -= 1
            if self._reads_left <= 0:
                # A concurrent transition wins the race after our read.
                self.by_id[server_id] = self._winner
        return loaded


def _server(
    *,
    community_id: uuid.UUID,
    server_id: uuid.UUID,
    desired: DesiredState = DesiredState.STOPPED,
    observed: ObservedState = ObservedState.STOPPED,
    worker_id: uuid.UUID | None = None,
    config: dict[str, object] | None = None,
    bedrock_port: int | None = None,
) -> Server:
    return Server(
        id=ServerId(server_id),
        community_id=CommunityId(community_id),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={} if config is None else config,
        desired_state=desired,
        observed_state=observed,
        observed_at=None,
        assigned_worker_id=None if worker_id is None else WorkerId(worker_id),
        created_at=_NOW,
        updated_at=_NOW,
        bedrock_port=bedrock_port,
    )


def _ids() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    return uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


async def test_start_places_sets_running_and_dispatches() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.RUNNING
    assert result.assigned_worker_id == WorkerId(worker)
    # Hydrate precedes the launch (FR-DATA-4), then StartServer dispatches.
    assert cp.dispatched == [
        ("hydrate", WorkerId(worker), ServerId(server_id)),
        ("start", WorkerId(worker), ServerId(server_id)),
    ]
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == []


async def test_start_raises_eula_not_accepted_when_eula_txt_missing() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    # FakeFileStore with no seeded eula.txt -> read_file raises ServerFileNotFoundError.
    file_store = FakeFileStore()
    use_case = StartServer(
        uow=uow,
        control_plane=FakeControlPlane(place_to=WorkerId(worker)),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=file_store,
    )

    with pytest.raises(EulaNotAcceptedError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_start_raises_eula_not_accepted_when_eula_txt_says_false() -> None:
    # A ``#`` line is a comment the server does not read, so ``#eula=true`` beside
    # ``eula=false`` leaves the EULA unaccepted.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    file_store = FakeFileStore()
    file_store.files["eula.txt"] = b"eula=false\n#eula=true\n"
    use_case = StartServer(
        uow=uow,
        control_plane=FakeControlPlane(place_to=WorkerId(worker)),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=file_store,
    )

    with pytest.raises(EulaNotAcceptedError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_start_accepts_an_eula_txt_with_blanks_around_the_separator() -> None:
    # The server reads eula.txt as a Java properties file, where ``eula = true`` is the
    # key ``eula`` with the value ``true``.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    file_store = FakeFileStore()
    file_store.files["eula.txt"] = b"eula = true\n"
    use_case = StartServer(
        uow=uow,
        control_plane=FakeControlPlane(place_to=WorkerId(worker)),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=file_store,
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.RUNNING


async def test_start_with_accept_eula_writes_eula_and_starts() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    file_store = FakeFileStore()
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=file_store,
    )

    result = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        accept_eula=True,
    )

    assert result.desired_state is DesiredState.RUNNING
    assert file_store.files["eula.txt"] == b"eula=true\n"


async def test_start_refuses_a_server_whose_creation_did_not_finish() -> None:
    # The working set of a server whose create seed or import stopped part-way is only
    # what got written. The start is refused before it writes the EULA it was asked to
    # accept, places the server, or dispatches anything.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    server = _server(community_id=community, server_id=server_id)
    server.creation_incomplete = True
    uow.servers.seed(server)
    file_store = FakeFileStore()
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=file_store,
    )

    with pytest.raises(ServerCreationIncompleteError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            accept_eula=True,
        )

    assert file_store.files == {}
    assert cp.dispatched == []
    assert cp.incremented == []
    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.desired_state, stored.assigned_worker_id) == (
        DesiredState.STOPPED,
        None,
    )


async def test_start_forwards_request_memory_and_committed_accounting() -> None:
    # Resource-aware placement: the use case sums the declared resources of the servers
    # already running on each Worker and forwards them, plus this server's own memory
    # request, through the control-plane seam.
    community, server_id, worker = _ids()
    other_worker = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            config={"memory_limit_mb": 2048, "cpu_millis": 1000},
        )
    )
    # An unrelated server already running on `other_worker` contributes commitments.
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=uuid.uuid4(),
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=other_worker,
            config={"memory_limit_mb": 4096, "cpu_millis": 1500},
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert cp.place_memory_limit_mb == 2048
    assert cp.place_committed_by_worker == {
        WorkerId(other_worker): CommittedResources(cpu_millis=1500)
    }


async def test_start_records_resolved_jar_key_in_config() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    provisioner = FakeJarProvisioner(key="a" * 64)
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=provisioner,
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    # The ensure ran (before placement), and the resolved key is persisted.
    assert provisioner.calls == [("vanilla", "1.21.1", None, None)]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.config[JAR_KEY_CONFIG_FIELD] == "a" * 64
    assert JAR_SOURCE_CONFIG_FIELD in stored.config


async def test_start_persists_both_jar_config_fields() -> None:
    """Both the pool key and the source fingerprint are written to config."""
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    provisioner = FakeJarProvisioner(key="b" * 64, source="sha1:cafe0123")
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=provisioner,
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.config[JAR_KEY_CONFIG_FIELD] == "b" * 64
    assert stored.config[JAR_SOURCE_CONFIG_FIELD] == "sha1:cafe0123"


async def test_start_passes_known_source_to_provisioner() -> None:
    """When a server already has a recorded source fingerprint, it is forwarded."""
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            config={
                JAR_KEY_CONFIG_FIELD: "c" * 64,
                JAR_SOURCE_CONFIG_FIELD: "sha1:oldfingerprint",
            },
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    provisioner = FakeJarProvisioner(key="c" * 64)
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=provisioner,
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert provisioner.calls == [("vanilla", "1.21.1", "c" * 64, "sha1:oldfingerprint")]


async def test_start_jar_update_does_not_skip_hydrate_when_held_is_stale() -> None:
    """When the JAR changes and the Worker holds a stale generation, hydrate runs
    (the normal path: the new JAR is delivered via hydrate)."""
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            config={JAR_KEY_CONFIG_FIELD: "d" * 64},
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        # Worker holds generation 0, store is at 1 -> stale, should hydrate.
        held={(WorkerId(worker), ServerId(server_id)): 0},
    )
    provisioner = FakeJarProvisioner(key="e" * 64)  # different key = JAR updated
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=provisioner,
        store_generation=FakeStoreGenerationReader(generation=1),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert ("hydrate", WorkerId(worker), ServerId(server_id)) in cp.dispatched


async def test_start_jar_update_skips_hydrate_when_held_is_fresh_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the JAR changes but the Worker holds a fresh generation, skip hydrate for
    world safety but log a warning, on every such start."""
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            config={
                JAR_KEY_CONFIG_FIELD: "d" * 64,
                JAR_DELIVERED_CONFIG_FIELD: "d" * 64,
            },
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        # Worker holds generation 5, store is at 5 -> fresh, skip hydrate.
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )
    provisioner = FakeJarProvisioner(key="e" * 64)  # different key = JAR updated
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=provisioner,
        store_generation=FakeStoreGenerationReader(generation=5),
        file_store=FakeFileStore(seed_eula=True),
    )

    with caplog.at_level(logging.WARNING):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert ("hydrate", WorkerId(worker), ServerId(server_id)) not in cp.dispatched
    assert "JAR updated" in caplog.text
    assert "skip-hydrate is active" in caplog.text
    # The deferral: the start runs whatever ``server.jar`` the retained set holds, while
    # the row records the new key for the next hydrate.
    assert ("start", WorkerId(worker), ServerId(server_id)) in cp.dispatched
    assert cp.start_jar_relpath == "server.jar"
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.config[JAR_KEY_CONFIG_FIELD] == "e" * 64

    # The server stops and keeps its set on the Worker. The next start skips the hydrate
    # again, still runs JAR d, and so warns again.
    stored.desired_state = DesiredState.STOPPED
    stored.assigned_worker_id = None
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [kind for kind, _, _ in cp.dispatched] == ["start", "start"]
    assert f"JAR updated ({'d' * 64} -> {'e' * 64})" in caplog.text


async def test_start_after_a_failed_hydrate_still_warns_of_the_jar_update(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed hydrate does not hide the JAR change from the next start."""
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))

    def start_server(cp: FakeControlPlane, key: str) -> StartServer:
        return StartServer(
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
            jar_provisioner=FakeJarProvisioner(key=key),
            store_generation=FakeStoreGenerationReader(generation=5),
            file_store=FakeFileStore(seed_eula=True),
        )

    # A start hydrates JAR d onto the Worker, and the server stops.
    await start_server(FakeControlPlane(place_to=WorkerId(worker)), "d" * 64)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    stopped = uow.servers.by_id[ServerId(server_id)]
    stopped.desired_state = DesiredState.STOPPED
    stopped.assigned_worker_id = None
    # Upstream then publishes JAR e. The next start hydrates, and the hydrate fails.
    failed = CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom")
    with pytest.raises(CommandDispatchError):
        await start_server(
            FakeControlPlane(place_to=WorkerId(worker), outcomes={"hydrate": failed}),
            "e" * 64,
        )(community_id=CommunityId(community), server_id=ServerId(server_id))
    # The Worker then reports a working set as fresh as the store, so the next
    # start on it skips the hydrate and runs JAR d.
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )

    with caplog.at_level(logging.WARNING):
        await start_server(cp, "e" * 64)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [kind for kind, _, _ in cp.dispatched] == ["start"]
    assert f"JAR updated ({'d' * 64} -> {'e' * 64})" in caplog.text


async def test_place_and_start_persists_both_jar_config_fields() -> None:
    """place_and_start also records the source fingerprint."""
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    provisioner = FakeJarProvisioner(key="a" * 64, source="sha1:abc123")
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=provisioner,
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case.place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.config[JAR_KEY_CONFIG_FIELD] == "a" * 64
    assert stored.config[JAR_SOURCE_CONFIG_FIELD] == "sha1:abc123"


async def test_place_and_start_of_an_orphan_its_pin_refuses_places_nothing() -> None:
    # A pinned server is placed only on its Worker. The fake places any other request on
    # ``elsewhere``, so a placement that dropped the pin would start the orphan there.
    community, server_id, pinned = _ids()
    elsewhere = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    orphan = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.UNKNOWN,
    )
    orphan.pinned_worker_id = WorkerId(pinned)
    uow.servers.seed(orphan)
    cp = FakeControlPlane(
        place_to=elsewhere,
        pin_refusals={WorkerId(pinned): PinnedWorkerState.NOT_CONNECTED},
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(PinnedWorkerUnavailableError) as excinfo:
        await use_case.place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.worker_state is PinnedWorkerState.NOT_CONNECTED
    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.desired_state, stored.assigned_worker_id) == (
        DesiredState.RUNNING,
        None,
    )
    assert cp.dispatched == []
    assert cp.reserved == []


async def test_start_fails_before_placement_when_jar_provisioning_fails() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(fail=True),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(JarProvisioningError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # No placement, no dispatch, no desired-state flip: the start failed cleanly.
    assert cp.dispatched == []
    assert cp.incremented == []
    survivor = uow.servers.by_id[ServerId(server_id)]
    assert survivor.desired_state is DesiredState.STOPPED
    assert survivor.assigned_worker_id is None
    assert JAR_KEY_CONFIG_FIELD not in survivor.config


async def test_start_when_already_running_is_conflict() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    use_case = StartServer(
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_start_with_no_eligible_worker_is_typed_error() -> None:
    community, server_id, _ = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=None)
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(NoEligibleWorkerError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    # Nothing was committed or dispatched.
    assert uow.servers.by_id[ServerId(server_id)].desired_state is DesiredState.STOPPED
    assert cp.dispatched == []


async def test_two_concurrent_starts_only_one_takes_the_last_slot() -> None:
    # The placement capacity race: two starts of DIFFERENT servers run concurrently
    # against a worker with a single capacity slot. The reservation taken at placement
    # time means exactly one places and starts; the other sees no eligible worker.
    # Backed by the real registry + control-plane adapter so the actual reservation
    # runs.
    import asyncio

    from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
    from tests.fleet.fakes import FakeClock as FleetFakeClock
    from tests.fleet.fakes import make_worker, register_rebuilt

    community = uuid.uuid4()
    server_a, server_b = uuid.uuid4(), uuid.uuid4()
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(
        clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
    )
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), max_servers=1, at=_NOW)
    )
    cp = _registry_backed_control_plane(registry)

    # Yield between placement and commit so BOTH starts read the worker's load (taking
    # their reservation at _place) before EITHER commits and confirms. Without this
    # barrier none of the fakes suspends between _place and commit, so asyncio.gather
    # would run the two starts strictly sequentially, and the second would see the
    # first's committed load even if placement reserved nothing.
    class _YieldingUnitOfWork(FakeUnitOfWork):
        async def commit(self) -> None:
            await asyncio.sleep(0)
            await super().commit()

    async def start(server_id: uuid.UUID) -> object:
        uow = _YieldingUnitOfWork()
        uow.servers.seed(_server(community_id=community, server_id=server_id))
        use_case = StartServer(
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
            jar_provisioner=FakeJarProvisioner(),
            store_generation=FakeStoreGenerationReader(),
            file_store=FakeFileStore(seed_eula=True),
        )
        try:
            return await use_case(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )
        except NoEligibleWorkerError as exc:
            return exc

    results = await asyncio.gather(start(server_a), start(server_b))

    placed = [r for r in results if isinstance(r, Server)]
    rejected = [r for r in results if isinstance(r, NoEligibleWorkerError)]
    assert len(placed) == 1
    assert len(rejected) == 1
    # The committed load reflects exactly one placement: the worker is not
    # oversubscribed past its single slot.
    assert registry.list_workers()[0].assigned_count == 1


async def test_reregister_between_commit_and_increment_does_not_double_count() -> None:
    # The worker re-registers (resetting its count) and is rebuilt from the
    # authoritative tally — which already includes this server's just-committed row — in
    # the window between the lifecycle commit and the increment. The deferred increment
    # must then be a no-op, not a second count.
    from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
    from tests.fleet.fakes import FakeClock as FleetFakeClock
    from tests.fleet.fakes import make_worker, register_rebuilt

    community, server_id, _ = _ids()
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(
        clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
    )
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), max_servers=4, at=_NOW)
    )
    cp = _registry_backed_control_plane(registry)

    # A UnitOfWork whose commit simulates a Worker reconnect landing mid-commit: the
    # registry resets the count and rebuilds from the tally, which already includes
    # this committed server id.
    class _ReregisteringUnitOfWork(FakeUnitOfWork):
        async def commit(self) -> None:
            await super().commit()
            session = registry.register(
                make_worker(worker_id=str(worker_uuid), at=_NOW)
            )
            epoch = registry.assignment_epoch(FleetWorkerId(str(worker_uuid)))
            registry.set_assignment(
                FleetWorkerId(str(worker_uuid)), session, {str(server_id): 0}, epoch
            )

    uow = _ReregisteringUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    # The rebuild counted the row once; the post-commit increment is a no-op, so the
    # load is exactly 1 (not 2).
    assert registry.list_workers()[0].assigned_count == 1


async def test_start_skips_hydrate_when_held_generation_is_fresh() -> None:
    # When the placed Worker holds a generation >= the store's, hydrating would roll
    # back region data. __call__ applies the gate redispatch_start does.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )
    await _start_server(uow, cp, store_generation=5)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["start"]


async def test_start_skips_hydrate_when_held_generation_is_above_the_store() -> None:
    # The held generation is what the Worker reports, and the gate only compares it. A
    # value above the store's, which no publish ever minted, therefore skips the hydrate
    # too — including the one a backup restore or an at-rest edit relies on to reach the
    # Worker. This pins the gate's limit; it is not a statement that the limit is
    # wanted.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 2**64 - 1},
    )
    await _start_server(uow, cp, store_generation=6)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["start"]


async def test_start_hydrates_when_held_generation_is_stale() -> None:
    # When the Worker holds a stale generation, __call__ must hydrate to get the latest
    # working set before starting.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 3},
    )
    await _start_server(uow, cp, store_generation=8)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]


async def test_start_hydrates_when_worker_holds_nothing() -> None:
    # No held entry -> held_generation is None -> hydrate.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    await _start_server(uow, cp, store_generation=2)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]


async def test_start_records_the_hydrated_generation_as_held() -> None:
    # A server placed after its Worker registered is absent from the registration
    # advertisement, so the start hydrates. Once that hydrate SUCCEEDS the Worker's
    # scratch IS the store's working set, so the generation is recorded — the next
    # restart can then skip the hydrate and take the short reconciler grace.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))

    await _start_server(uow, cp, store_generation=6)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]
    assert cp.recorded_held == [(WorkerId(worker), ServerId(server_id), 6)]


async def test_start_records_the_worker_declared_generation_over_the_preread() -> None:
    # The Worker declares on the hydrate's CommandResult the exact generation it served
    # and stamped on disk. The API prefers that declaration over its own pre-dispatch
    # store read, which can only understate — a publish landing between the read and the
    # hydrate's completion leaves the pre-read behind. Here the Worker declares 9 while
    # the store read at dispatch was 6; the recorded value must be the declared 9, so
    # the next start sees what the Worker really holds.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    declared = CommandOutcome(status=CommandStatus.OK, held_generation=9)
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"hydrate": declared})

    await _start_server(uow, cp, store_generation=6)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]
    assert cp.recorded_held == [(WorkerId(worker), ServerId(server_id), 9)]


async def test_start_falls_back_to_the_preread_when_the_worker_declares_nothing() -> (
    None
):
    # A Worker that declares no held generation on the hydrate result leaves the API
    # with the generation it read just before dispatching. That pre-read is the
    # conservative floor: a declared value can only be >= it.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    silent = CommandOutcome(status=CommandStatus.OK, held_generation=None)
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"hydrate": silent})

    await _start_server(uow, cp, store_generation=6)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]
    assert cp.recorded_held == [(WorkerId(worker), ServerId(server_id), 6)]


async def test_start_records_nothing_as_held_when_the_hydrate_fails() -> None:
    # A failed hydrate can leave a tree the Worker's own generation marker does not
    # claim. Recording it would make a later start skip the hydrate that would repair
    # it, so nothing is recorded.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    failed = CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom")
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"hydrate": failed})

    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp, store_generation=6)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.recorded_held == []


async def test_start_records_nothing_as_held_when_hydrate_is_skipped() -> None:
    # A skip-hydrate start changes nothing about what the Worker holds — the entry that
    # authorised the skip already says so.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )

    await _start_server(uow, cp, store_generation=5)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [k for k, _, _ in cp.dispatched] == ["start"]
    assert cp.recorded_held == []


async def test_start_survives_a_generation_read_failure_before_the_hydrate() -> None:
    # The held-inventory refresh reads the store generation a SECOND time, right before
    # the hydrate. That read feeds a bookkeeping mirror, not a gate, so a transient
    # Storage failure there must not fail the launch it rides on: the hydrate and the
    # start must still be dispatched, the start must still succeed, and the committed
    # intent must NOT be compensated. Only the refresh is skipped, leaving the entry as
    # it was so the next start hydrates.
    #
    # The FIRST read is the skip-hydrate gate and keeps its own contract — a failure
    # there compensates and raises, pinned by the test below.
    community, server_id, worker = _ids()

    class _FlakySecondRead(FakeStoreGenerationReader):
        """Succeeds on the gate read, fails on the refresh read."""

        def __init__(self) -> None:
            super().__init__(generation=6)
            self.reads = 0

        async def current_stamp(
            self, *, community_id: CommunityId, server_id: ServerId
        ) -> StoreStamp:
            self.reads += 1
            if self.reads == 2:
                raise OSError("storage hiccup")
            return await super().current_stamp(
                community_id=community_id, server_id=server_id
            )

    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    store_generation = _FlakySecondRead()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=store_generation,
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert store_generation.reads == 2  # the refresh read really did happen and fail
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]
    assert cp.recorded_held == []  # refresh skipped, entry left as it was
    started = uow.servers.by_id[ServerId(server_id)]
    assert started.desired_state is DesiredState.RUNNING
    assert started.assigned_worker_id == WorkerId(worker)


async def test_start_generation_read_failure_compensates_without_dispatching() -> None:
    # The post-commit generation-gate read is a PRE-dispatch step: a transient Storage
    # failure there sent no start command, so the committed intent must compensate back
    # to desired=stopped and the original error must reach the caller. Otherwise the
    # caller would see "start failed" while the reconciler later started the server from
    # the surviving intent.
    community, server_id, worker = _ids()

    class _FailingStoreGeneration(FakeStoreGenerationReader):
        async def current_stamp(
            self, *, community_id: CommunityId, server_id: ServerId
        ) -> StoreStamp:
            raise OSError("storage hiccup")

    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=_FailingStoreGeneration(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(OSError, match="storage hiccup"):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # Nothing was ever sent to the Worker, and the intent is reverted.
    assert cp.dispatched == []
    reverted = uow.servers.by_id[ServerId(server_id)]
    assert reverted.desired_state is DesiredState.STOPPED
    assert reverted.assigned_worker_id is None
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == [WorkerId(worker)]


async def test_start_hydrate_failure_compensates_without_dispatching_start() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    # The hydrate dispatch fails; the launch must never be attempted (FR-DATA-4:
    # the working set must be in place before the process starts).
    failed = CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom")
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"hydrate": failed})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # Only hydrate was dispatched; start was never reached.
    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate"]
    reverted = uow.servers.by_id[ServerId(server_id)]
    assert reverted.desired_state is DesiredState.STOPPED
    assert reverted.assigned_worker_id is None
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == [WorkerId(worker)]


async def test_start_failure_after_successful_hydrate_compensates() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    # Hydrate succeeds, then the launch fails with a genuine refusal (e.g.
    # INTERNAL — NOT an INVALID_STATE, which means already-running and is treated
    # as convergence): both dispatches ran, and the committed intent must still be
    # compensated.
    busy = CommandOutcome(status=CommandStatus.INTERNAL, message="boom")
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"start": busy})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "start"]
    reverted = uow.servers.by_id[ServerId(server_id)]
    assert reverted.desired_state is DesiredState.STOPPED
    assert reverted.assigned_worker_id is None
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == [WorkerId(worker)]


@pytest.mark.parametrize(
    ("precondition", "reason"),
    [
        ("command_expired", "command_expired"),
        ("backend_unavailable", "worker_unavailable"),
    ],
)
async def test_a_start_refused_expired_or_unavailable_keeps_its_worker(
    precondition: str, reason: str
) -> None:
    # Neither answer proves that nothing of the server runs on the Worker. An EXPIRED
    # start may have waited behind a restart of the server, and an UNAVAILABLE one may
    # have left a container the driver could not end. So the start keeps desired=running
    # and the assignment, as place_and_start does, and the reconciler retries it on that
    # Worker. Each keeps its own reason at the edge.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    refused = CommandOutcome(
        status=worker_status("StartServer", precondition), message="refused"
    )
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"start": refused})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == reason
    kept = uow.servers.by_id[ServerId(server_id)]
    assert (kept.desired_state, kept.assigned_worker_id) == (
        DesiredState.RUNNING,
        WorkerId(worker),
    )
    assert cp.decremented == []


async def test_start_lost_response_after_dispatch_keeps_assignment() -> None:
    # Hydrate succeeds, the start command is SENT, then its response is lost
    # (WorkerUnavailableError, i.e. a CommandTimedOut / stream death). The Worker MAY
    # have applied it, so __call__ must NOT compensate — keep desired=running and the
    # assignment so the reconciler redispatches to the SAME Worker (an INVALID_STATE
    # there resolves it as already-running). Compensating here would orphan a live
    # instance and let a later start place a second one on a different Worker.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker), unavailable_kinds={"start"})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(WorkerUnavailableError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The start command was attempted (sent) before the response was lost.
    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "start"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    # No compensation: the load increment stands, nothing is decremented.
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == []


async def test_start_pre_dispatch_unavailable_compensates() -> None:
    # A WorkerUnavailableError BEFORE the start was sent (here a hydrate the Worker was
    # not connected for, so it was never sent) means the start never reached the Worker,
    # so __call__ must compensate the committed intent it created: revert
    # desired->stopped, unassign, and decrement the load.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker), unavailable_kinds={"hydrate"})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(WorkerUnavailableError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The start was never sent — only the hydrate was attempted.
    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate"]
    reverted = uow.servers.by_id[ServerId(server_id)]
    assert reverted.desired_state is DesiredState.STOPPED
    assert reverted.assigned_worker_id is None
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == [WorkerId(worker)]


async def test_start_invalid_state_outcome_keeps_assignment_as_running() -> None:
    # INVALID_STATE returned to __call__ is not a "nothing started" refusal: the Worker
    # answers a start with it only when an instance for this server is ALREADY live
    # there. Compensating (desired->stopped + unassign + decrement) would orphan that
    # live instance and let a later start place a SECOND one on a different Worker. So
    # __call__ must converge like redispatch_start: keep desired=running + the
    # assignment, record observed=running, and return success — no compensation, no
    # decrement.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=CommandStatus.INVALID_STATE, message="already running"
            )
        },
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.RUNNING
    assert result.observed_state is ObservedState.RUNNING
    assert result.observed_at == _NOW
    # The start was sent; no compensation followed.
    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "start"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.observed_state is ObservedState.RUNNING
    assert stored.observed_at == _NOW
    # No accounting drift: the load increment stands, nothing is decremented.
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == []


async def test_start_busy_outcome_keeps_assignment_without_converging() -> None:
    # BUSY returned to __call__ post-dispatch: another lifecycle command for this id is
    # in flight on the Worker, or it holds a failed-stop orphan, and the outcome is
    # UNKNOWN -- distinct from INVALID_STATE (already running). So __call__ must NOT
    # converge observed=running (the raced original may still FAIL and leave the server
    # down), and must NOT compensate (a same-Worker redispatch is required to honor the
    # start once the in-flight command settles). It raises a retryable conflict while
    # KEEPING desired=running + the assignment, with no decrement.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(status=CommandStatus.BUSY, message="in flight")
        },
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The start was sent (post-dispatch BUSY), and NO compensation followed.
    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "start"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    # No speculative convergence: observed is NOT recorded as running.
    assert stored.observed_state is not ObservedState.RUNNING
    # The load increment stands; nothing is decremented (assignment kept for retry).
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == []


# The Worker's answer to a hydrate of a server it already runs: the code is the contract
# row's, so these tests track what the Worker really emits.
_HYDRATE_OVER_LIVE_INSTANCE = CommandOutcome(
    status=worker_status("HydrateTrigger", "instance_running"),
    message="instancemanager: server already running",
)


async def test_start_whose_hydrate_finds_the_server_live_keeps_it_there() -> None:
    # The placed Worker refused the hydrate because it already runs an instance of this
    # server. That instance is live, so the start must not revert to (stopped,
    # unassigned): the row keeps desired=running and this Worker, records
    # observed=running, and the user gets the start verb's "already running" conflict.
    # No start is sent, the placement load stands, and the tunnel follows the instance.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(community_id=community, server_id=server_id, bedrock_port=19132)
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker), outcomes={"hydrate": _HYDRATE_OVER_LIVE_INSTANCE}
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.observed_state is ObservedState.RUNNING
    assert stored.observed_at == _NOW
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == []
    # Nothing withdrew the intent, so a re-sent start of it is not held back.
    assert use_case.stop_intents.current(ServerId(server_id)) == 0
    assert tunnel_sync.calls == [(ServerId(server_id), WorkerId(worker), 19132, True)]


async def test_a_stop_after_the_start_kept_the_server_stops_that_instance() -> None:
    # Once the start kept the server on the Worker that already runs it, a stop is an
    # ordinary stop of that Worker's instance: it is sent there, the final snapshot
    # follows, and the server is released.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker), outcomes={"hydrate": _HYDRATE_OVER_LIVE_INSTANCE}
    )
    clock = FakeClock(_NOW)
    start = StartServer(
        uow=uow,
        control_plane=cp,
        clock=clock,
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )
    with pytest.raises(InvalidLifecycleTransitionError):
        await start(community_id=CommunityId(community), server_id=ServerId(server_id))
    clock.set(_NOW + dt.timedelta(minutes=1))

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=clock,
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert cp.dispatched == [
        ("hydrate", WorkerId(worker), ServerId(server_id)),
        ("stop", WorkerId(worker), ServerId(server_id)),
        ("snapshot", WorkerId(worker), ServerId(server_id)),
    ]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id is None


async def test_start_after_a_hydrate_found_the_server_live_places_no_second() -> None:
    # Placement does not know which Worker runs an instance the row does not name, so a
    # second start may be placed on another Worker. Once the first start found the
    # server live on worker A, the second must be refused and must send nothing to
    # worker B: a start there would run the same world on two hosts.
    community, server_id, worker_a, worker_b = (*_ids(), uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = PlacementSequenceControlPlane(
        places=[WorkerId(worker_a), WorkerId(worker_b)],
        hydrate_outcomes={WorkerId(worker_a): _HYDRATE_OVER_LIVE_INSTANCE},
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )
    # The first start's own answer is pinned by the test above.
    with pytest.raises((InvalidLifecycleTransitionError, CommandDispatchError)):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.dispatched == [("hydrate", WorkerId(worker_a), ServerId(server_id))]
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(
        worker_a
    )


# The hydrate refusals that leave an instance of the server on the placed Worker
# possible, as the contract table names their Worker states: another command holds a
# reservation for the server, a failed-stop orphan may still run, a container the Worker
# does not track may run against the working set, or the hydrate waited past its budget
# and was never looked at.
_HYDRATE_REFUSALS_KEEPING_THE_WORKER = [
    pytest.param("command_in_flight", id="busy-in-flight"),
    pytest.param("orphan_pending", id="busy-orphan"),
    pytest.param("untracked_container", id="unavailable"),
    pytest.param("command_expired", id="expired"),
]

# The reason each of them answers a start with.
_REASON_FOR_REFUSED_HYDRATE = {
    "command_in_flight": "worker_busy",
    "orphan_pending": "worker_busy",
    "untracked_container": "worker_unavailable",
    "command_expired": "command_expired",
}


def _hydrate_refused(precondition: str) -> CommandOutcome:
    return CommandOutcome(
        status=worker_status("HydrateTrigger", precondition), message="refused"
    )


@pytest.mark.parametrize("precondition", _HYDRATE_REFUSALS_KEEPING_THE_WORKER)
async def test_start_whose_hydrate_may_meet_an_instance_keeps_the_worker(
    precondition: str,
) -> None:
    # The placed Worker refused the hydrate with an answer that does not rule out an
    # instance of this server there. Reverting would let a later start place the server
    # on another Worker while that instance runs, so the start keeps desired=running on
    # this Worker for the reconciler to retry. It records observed=unknown, never
    # running, and answers the refusal's reason.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={"hydrate": _hydrate_refused(precondition)},
    )
    use_case = _start_server(uow, cp)

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == _REASON_FOR_REFUSED_HYDRATE[precondition]
    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.observed_state is ObservedState.UNKNOWN
    # The placement's mark still stands: the Worker has not hydrated.
    assert stored.awaiting_hydrate is True
    assert cp.decremented == []
    assert use_case.stop_intents.current(ServerId(server_id)) == 0


@pytest.mark.parametrize("precondition", _HYDRATE_REFUSALS_KEEPING_THE_WORKER)
async def test_start_after_a_hydrate_that_may_meet_an_instance_places_no_second(
    precondition: str,
) -> None:
    # Once worker A kept the server, a second start is refused and sends nothing to
    # worker B, the next Worker placement would pick.
    community, server_id, worker_a, worker_b = (*_ids(), uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = PlacementSequenceControlPlane(
        places=[WorkerId(worker_a), WorkerId(worker_b)],
        hydrate_outcomes={WorkerId(worker_a): _hydrate_refused(precondition)},
    )
    use_case = _start_server(uow, cp)
    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.dispatched == [("hydrate", WorkerId(worker_a), ServerId(server_id))]
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(
        worker_a
    )


class _ReportsDuringTheHydrate(FakeControlPlane):
    """Worker A reports on the server while it refuses the hydrate.

    The placement commits at ``placed``. A's report lands at ``reported``, during
    the hydrate's round trip, and the refusal returns at ``answered``.
    """

    def __init__(
        self,
        uow: FakeUnitOfWork,
        clock: FakeClock,
        *,
        report: ObservedState,
        reported: dt.datetime,
        answered: dt.datetime,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            outcomes={"hydrate": _hydrate_refused("command_expired")}, **kwargs
        )
        self._uow = uow
        self._clock = clock
        self._report = report
        self._reported = reported
        self._answered = answered

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        self._clock.set(self._reported)
        await self._uow.servers.record_observed_state(
            server_id,
            self._report,
            self._reported,
            expected_worker=worker_id,
            detail="installer ran out of memory",
            reason=CrashReason.FORGE_INSTALL_OUT_OF_MEMORY,
        )
        self._clock.set(self._answered)
        return await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )


@pytest.mark.parametrize("report", [ObservedState.CRASHED, ObservedState.RUNNING])
@pytest.mark.parametrize("entry", ["start", "place_and_start"])
async def test_a_report_during_a_refused_hydrate_outranks_the_keep(
    entry: str, report: ObservedState
) -> None:
    # Worker A is named from the placement on, so its reports land while the hydrate
    # waits, an EXPIRED one up to its whole budget. The keep records unknown as of the
    # placement, so such a report, the newer fact, is not overwritten, nor the crash
    # reason that holds the reconciler back.
    placed = _NOW
    reported = _NOW + dt.timedelta(seconds=10)
    answered = _NOW + dt.timedelta(seconds=20)
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=(
                DesiredState.STOPPED if entry == "start" else DesiredState.RUNNING
            ),
        )
    )
    clock = FakeClock(placed)
    cp = _ReportsDuringTheHydrate(
        uow,
        clock,
        report=report,
        reported=reported,
        answered=answered,
        place_to=WorkerId(worker),
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=clock,
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError):
        if entry == "start":
            await use_case(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )
        else:
            await use_case.place_and_start(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.observed_state, stored.observed_at) == (report, reported)
    assert stored.crash_reason == (
        CrashReason.FORGE_INSTALL_OUT_OF_MEMORY
        if report is ObservedState.CRASHED
        else None
    )
    assert stored.assigned_worker_id == WorkerId(worker)


# A kept start leaves its Worker assigned without a hydrate. That Worker's scratch
# may be a leftover older than the store, so nothing may publish a snapshot from it
# until it holds the store's working set. The row carries ``awaiting_hydrate`` for
# that, from the placement to the hydrate.

_LATER = _NOW + dt.timedelta(minutes=1)


class _MarkAtDispatch(FakeControlPlane):
    """A :class:`FakeControlPlane` that notes the row's mark at each dispatch."""

    def __init__(self, uow: FakeUnitOfWork, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._uow = uow
        self.marks: list[tuple[str, bool]] = []

    async def _record(
        self, kind: str, worker_id: WorkerId, server_id: ServerId
    ) -> CommandOutcome:
        row = self._uow.servers.by_id.get(server_id)
        self.marks.append((kind, row is not None and row.awaiting_hydrate))
        return await super()._record(kind, worker_id, server_id)


def _kept_row(community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID) -> Server:
    """A row a start kept on ``worker`` after a refused hydrate."""

    server = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.UNKNOWN,
        worker_id=worker,
    )
    server.awaiting_hydrate = True
    return server


@pytest.mark.parametrize("entry", ["start", "place_and_start"])
async def test_a_placement_owes_the_hydrate_until_it_lands(entry: str) -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=(
                DesiredState.STOPPED if entry == "start" else DesiredState.RUNNING
            ),
        )
    )
    cp = _MarkAtDispatch(uow, place_to=WorkerId(worker))
    use_case = _start_server(uow, cp)

    if entry == "start":
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    else:
        await use_case.place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.marks == [("hydrate", True), ("start", False)]
    assert uow.servers.by_id[ServerId(server_id)].awaiting_hydrate is False


async def test_a_placement_whose_worker_holds_a_fresh_set_owes_no_hydrate() -> None:
    # The skip-hydrate decision proves the Worker holds the store's working set,
    # so the mark the placement set is cleared before the start goes out.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = _MarkAtDispatch(
        uow,
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )

    await _start_server(uow, cp, store_generation=5)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert cp.marks == [("start", False)]
    assert uow.servers.by_id[ServerId(server_id)].awaiting_hydrate is False


@pytest.mark.parametrize(
    ("held", "marks"),
    [
        (None, [("hydrate", True), ("start", False)]),
        (5, [("start", False)]),
    ],
    ids=["hydrate", "skip-hydrate"],
)
async def test_the_retried_start_of_a_kept_server_clears_the_mark(
    held: int | None, marks: list[tuple[str, bool]]
) -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_kept_row(community, server_id, worker))
    cp = _MarkAtDispatch(
        uow,
        held=({} if held is None else {(WorkerId(worker), ServerId(server_id)): held}),
    )

    await _start_server(uow, cp, store_generation=5).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert cp.marks == marks
    assert uow.servers.by_id[ServerId(server_id)].awaiting_hydrate is False


@pytest.mark.parametrize(
    ("held", "marks"),
    [
        (None, [("hydrate", True), ("start", False)]),
        (5, [("start", False)]),
    ],
    ids=["hydrate", "skip-hydrate"],
)
async def test_a_resent_start_that_hydrates_owes_the_hydrate_until_it_lands(
    held: int | None, marks: list[tuple[str, bool]]
) -> None:
    # The row is not marked: a hydrate on this Worker cleared the mark, or an instance
    # there reported running. The re-sent start hydrates the Worker when it does not
    # hold the store's working set, and it marks the row first, as a placement does, so
    # nothing publishes from that Worker until the hydrate lands. A start that skips the
    # hydrate owes none.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = _MarkAtDispatch(
        uow,
        held=({} if held is None else {(WorkerId(worker), ServerId(server_id)): held}),
    )

    await _start_server(uow, cp, store_generation=5).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert cp.marks == marks
    assert uow.servers.by_id[ServerId(server_id)].awaiting_hydrate is False


class _GenerationReadHook(FakeStoreGenerationReader):
    """A store whose generation read runs ``during`` first.

    ``waited`` counts the waits for the Worker's uploads.
    """

    def __init__(self, during: Callable[[], None]) -> None:
        super().__init__(generation=5)
        self._during = during
        self.waited = 0

    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        self._during()
        return await super().current_stamp(
            community_id=community_id, server_id=server_id
        )

    async def uploads_settled(
        self,
        *,
        community_id: CommunityId,
        server_id: ServerId,
        worker_id: WorkerId,
        timeout: float,
    ) -> bool:
        self.waited += 1
        return True


async def test_a_resent_start_whose_intent_was_withdrawn_marks_nothing() -> None:
    # While the re-sent start read the store's generation, a stop withdrew its intent
    # and a newer start placed the server on the same Worker and hydrated it, clearing
    # that placement's mark. The row reads as the re-sent start found it, but the intent
    # is no longer this start's: it answers the conflict before it marks the row or
    # waits, so the newer instance's snapshots still publish.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    intents = StopIntentCounter()

    def _withdrawn_and_placed_again() -> None:
        intents.bump(ServerId(server_id))
        uow.servers.by_id[ServerId(server_id)].updated_at = _LATER

    reader = _GenerationReadHook(_withdrawn_and_placed_again)
    start = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=reader,
        file_store=FakeFileStore(seed_eula=True),
        stop_intents=intents,
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await start.redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert (reader.waited, cp.dispatched) == (0, [])
    assert uow.servers.by_id[ServerId(server_id)].awaiting_hydrate is False


async def test_adopting_an_instance_on_a_kept_worker_clears_the_mark() -> None:
    # The Worker answers the retried hydrate INVALID_STATE: an instance of the server
    # runs there, and its snapshots capture its own working set, so no hydrate is owed.
    # No start launched that instance, so the trail names the adoption, with no actor:
    # no user is behind the reconciler's re-sent start.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_kept_row(community, server_id, worker))
    cp = FakeControlPlane(
        outcomes={
            "hydrate": CommandOutcome(
                status=worker_status("HydrateTrigger", "instance_running"),
                message="already running",
            )
        }
    )
    recorder = RecordingAuditRecorder()

    await dataclasses.replace(_start_server(uow, cp), audit=recorder).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.observed_state, stored.awaiting_hydrate) == (
        ObservedState.RUNNING,
        False,
    )
    assert recorder.events == [
        AuditEvent(
            operation=ops.SERVER_ADOPT_INSTANCE,
            outcome=Outcome.SUCCESS,
            actor_id=None,
            community_id=community,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    ]


async def test_a_start_whose_answer_was_lost_converges_without_an_adoption() -> None:
    # The start hydrated the Worker and sent the launch, whose answer was lost. The
    # re-sent start finds no record of what the Worker holds (a fresh control plane, as
    # after an API restart), so it hydrates, and the Worker refuses because it runs the
    # instance that start launched. The row converges to running, and the trail names no
    # adoption: the launch cleared the placement's mark, and the re-sent start puts back
    # its own mark once its hydrate is refused.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    recorder = RecordingAuditRecorder()
    lost = FakeControlPlane(place_to=WorkerId(worker), unavailable_kinds={"start"})
    with pytest.raises(WorkerUnavailableError):
        await dataclasses.replace(_start_server(uow, lost), audit=recorder)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    cp = FakeControlPlane(outcomes={"hydrate": _HYDRATE_OVER_LIVE_INSTANCE})

    await dataclasses.replace(_start_server(uow, cp), audit=recorder).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.observed_state, stored.awaiting_hydrate) == (
        ObservedState.RUNNING,
        False,
    )
    assert recorder.events == []


async def test_a_skipped_hydrate_the_worker_disproves_is_owed_again() -> None:
    # The Worker refused the start because the working set the skip relied on is not on
    # its disk. The skip proved nothing, so the mark it cleared is set again before the
    # replayed hydrate, which here is refused.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_kept_row(community, server_id, worker))
    cp = _MarkAtDispatch(
        uow,
        held={(WorkerId(worker), ServerId(server_id)): 5},
        outcomes={
            "start": CommandOutcome(
                status=CommandStatus.SERVER_NOT_FOUND,
                message=_WORKING_SET_ABSENT_LAUNCH_MESSAGE,
            ),
            "hydrate": _hydrate_refused("command_in_flight"),
        },
    )

    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp, store_generation=5).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.marks == [("start", False), ("hydrate", True)]
    assert uow.servers.by_id[ServerId(server_id)].awaiting_hydrate is True


class _HydrateNeverAnswers(FakeControlPlane):
    """A hydrate the Worker holds until the caller gives up on it."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.hydrating = asyncio.Event()

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        self.hydrating.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def test_a_start_cancelled_during_its_hydrate_leaves_the_hydrate_owed() -> None:
    # The start's task is cancelled while it waits on the hydrate, so nothing undoes the
    # start, and the Worker may then refuse that hydrate. The row keeps its Worker and
    # the placement's mark, so nothing publishes that Worker's scratch until a hydrate
    # lands.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = _HydrateNeverAnswers(place_to=WorkerId(worker))
    start = asyncio.create_task(
        _start_server(uow, cp)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    )
    await cp.hydrating.wait()

    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start

    stored = uow.servers.by_id[ServerId(server_id)]
    assert (
        stored.desired_state,
        stored.assigned_worker_id,
        stored.awaiting_hydrate,
    ) == (DesiredState.RUNNING, WorkerId(worker), True)


async def _keep_on_refused_hydrate(
    precondition: str,
    *,
    servers: FakeServerRepository | None = None,
) -> tuple[FakeUnitOfWork, FakeControlPlane, dict[str, CommandOutcome], ServerId]:
    """Run a user start whose hydrate ``precondition`` refuses; return its pieces.

    The returned outcomes are the control plane's own, so a test can change the
    Worker's next answers.
    """

    community, server_id, worker = _ids()
    uow = FakeUnitOfWork(servers=servers)
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    outcomes = {"hydrate": _hydrate_refused(precondition)}
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes=outcomes)
    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.assigned_worker_id, stored.awaiting_hydrate) == (
        WorkerId(worker),
        True,
    )
    return uow, cp, outcomes, ServerId(server_id)


def _stop_use_case(uow: FakeUnitOfWork, cp: FakeControlPlane) -> StopServer:
    # A minute after the keep, so its observed writes are newer than the keep's.
    return StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_LATER),
    )


_NOT_FOUND = CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND, message="gone")


def _assert_released_without_a_snapshot(
    uow: FakeUnitOfWork, cp: FakeControlPlane, server_id: ServerId
) -> None:
    assert "snapshot" not in [kind for kind, _, _ in cp.dispatched]
    stored = uow.servers.by_id[server_id]
    assert (stored.assigned_worker_id, stored.awaiting_hydrate) == (None, False)


@pytest.mark.parametrize("precondition", _HYDRATE_REFUSALS_KEEPING_THE_WORKER)
async def test_a_stop_of_a_kept_server_takes_no_snapshot_from_its_worker(
    precondition: str,
) -> None:
    # The refusal has cleared and the Worker tracks no instance, so it answers the stop
    # SERVER_NOT_FOUND. The release that answer owes would publish the Worker's scratch
    # first. Its hydrate never landed, so the store stands.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate(precondition)
    outcomes["stop"] = _NOT_FOUND

    await _stop_use_case(uow, cp)(
        community_id=uow.servers.by_id[server_id].community_id, server_id=server_id
    )

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "stop"]
    _assert_released_without_a_snapshot(uow, cp, server_id)


@pytest.mark.parametrize("precondition", _HYDRATE_REFUSALS_KEEPING_THE_WORKER)
async def test_a_replayed_stop_of_a_kept_server_takes_no_snapshot(
    precondition: str,
) -> None:
    # The same through the reconciler's redispatch_stop: the first stop was refused, and
    # the replay is answered SERVER_NOT_FOUND.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate(precondition)
    community_id = uow.servers.by_id[server_id].community_id
    outcomes["stop"] = _hydrate_refused("command_in_flight")
    stop = _stop_use_case(uow, cp)
    with pytest.raises(CommandDispatchError):
        await stop(community_id=community_id, server_id=server_id)
    outcomes["stop"] = _NOT_FOUND

    await stop.redispatch_stop(community_id=community_id, server_id=server_id)

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "stop", "stop"]
    _assert_released_without_a_snapshot(uow, cp, server_id)


@pytest.mark.parametrize("observed", [ObservedState.STOPPED, ObservedState.CRASHED])
async def test_a_stale_clear_of_a_kept_server_takes_no_snapshot(
    observed: ObservedState,
) -> None:
    # The same through clear_stale_assignment: the stop was refused, then the Worker
    # reported the server at rest under the stop intent.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate("orphan_pending")
    community_id = uow.servers.by_id[server_id].community_id
    worker_id = uow.servers.by_id[server_id].assigned_worker_id
    outcomes["stop"] = _hydrate_refused("orphan_pending")
    stop = _stop_use_case(uow, cp)
    with pytest.raises(CommandDispatchError):
        await stop(community_id=community_id, server_id=server_id)
    await uow.servers.record_observed_state(
        server_id,
        observed,
        _LATER + dt.timedelta(seconds=1),
        expected_worker=worker_id,
    )

    await stop.clear_stale_assignment(
        community_id=community_id,
        server_id=server_id,
        worker_connected=True,
    )

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "stop"]
    _assert_released_without_a_snapshot(uow, cp, server_id)


@pytest.mark.parametrize("refusal_write", ["lands", "fails", "fails-then-busy"])
@pytest.mark.parametrize("then", ["second-stop", "reconciler"])
@pytest.mark.parametrize("observed", [ObservedState.STOPPED, ObservedState.CRASHED])
async def test_a_kept_server_whose_stop_was_refused_over_a_leftover_stays_held(
    observed: ObservedState, then: str, refusal_write: str
) -> None:
    # The Worker refused the stop UNAVAILABLE: a container of the server it does not
    # track may still run. No final snapshot asks it about that container on a row
    # awaiting its hydrate, so even once the Worker reports the server at rest, neither
    # a second stop nor the reconciler releases the row until the Worker confirms a
    # stop. That holds when a database outage fails the write of the refusal too: the
    # row then records none, and this process's record of the failed write holds it
    # until a stop sent again writes the refusal, as one the Worker answers BUSY does.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate(
        "untracked_container",
        servers=(
            None
            if refusal_write == "lands"
            else RefusalWriteFailsRepository(
                DatabaseOutageError("database unreachable")
            )
        ),
    )
    community_id = uow.servers.by_id[server_id].community_id
    worker_id = uow.servers.by_id[server_id].assigned_worker_id
    refused = CommandOutcome(
        status=worker_status("StopServer", "untracked_container"), message="refused"
    )
    outcomes["stop"] = refused
    stop = _stop_use_case(uow, cp)
    with pytest.raises(CommandDispatchError):
        await stop(community_id=community_id, server_id=server_id)
    assert uow.servers.by_id[server_id].final_snapshot_refusal is (
        FinalSnapshotRefusal.UNAVAILABLE if refusal_write == "lands" else None
    )
    await uow.servers.record_observed_state(
        server_id,
        observed,
        _LATER + dt.timedelta(seconds=1),
        expected_worker=worker_id,
    )
    stops = ["stop", "stop"]
    if refusal_write == "fails-then-busy":
        outcomes["stop"] = CommandOutcome(status=CommandStatus.BUSY, message="busy")
        with pytest.raises(CommandDispatchError):
            await stop(community_id=community_id, server_id=server_id)
        outcomes["stop"] = refused
        stops.append("stop")

    if then == "second-stop":
        with pytest.raises(CommandDispatchError):
            await stop(community_id=community_id, server_id=server_id)
    else:
        # The app's one record of each, as the HTTP stop's.
        await _reconciler(
            uow,
            cp,
            FakeClock(_LATER + dt.timedelta(seconds=_GRACE + 2)),
            stop_refusals=stop.stop_refusals,
            unannounced_refusals=stop.unannounced_refusals,
        ).tick()

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", *stops]
    stored = uow.servers.by_id[server_id]
    assert (stored.assigned_worker_id, stored.final_snapshot_refusal) == (
        worker_id,
        FinalSnapshotRefusal.UNAVAILABLE,
    )


async def test_the_operator_releases_a_kept_server_held_by_a_failed_refusal_write() -> (
    None
):
    # A database outage failed the write of the Worker's UNAVAILABLE refusal, so only
    # this process's record of that write holds the kept server, also past a re-sent
    # stop the Worker answers BUSY, whose own write of the refusal the outage fails too.
    # Release without saving releases it as it releases one whose row records the
    # refusal, and the record ends with the hold.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate(
        "untracked_container",
        servers=RefusalWriteFailsRepository(
            DatabaseOutageError("database unreachable"),
            DatabaseOutageError("database unreachable"),
        ),
    )
    community_id = uow.servers.by_id[server_id].community_id
    worker_id = uow.servers.by_id[server_id].assigned_worker_id
    outcomes["stop"] = CommandOutcome(
        status=worker_status("StopServer", "untracked_container"), message="refused"
    )
    stop = _stop_use_case(uow, cp)
    with pytest.raises(CommandDispatchError):
        await stop(community_id=community_id, server_id=server_id)
    await uow.servers.record_observed_state(
        server_id,
        ObservedState.STOPPED,
        _LATER + dt.timedelta(seconds=1),
        expected_worker=worker_id,
    )
    outcomes["stop"] = CommandOutcome(status=CommandStatus.BUSY, message="busy")
    with pytest.raises(CommandDispatchError):
        await stop(community_id=community_id, server_id=server_id)
    stored = uow.servers.by_id[server_id]
    assert (stored.assigned_worker_id, stored.final_snapshot_refusal) == (
        worker_id,
        None,
    )

    released = await ReleaseHeldServer(
        uow=uow,
        stop_convergence=stop.stop_convergence,
        unannounced_refusals=stop.unannounced_refusals,
        store_generation=FakeStoreGenerationReader(),
        bedrock_tunnel_sync=NullBedrockTunnelSync(),
    )(community_id=community_id, server_id=server_id)

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "stop", "stop"]
    assert released.assigned_worker_id is None
    assert uow.servers.by_id[server_id].assigned_worker_id is None
    assert not stop.unannounced_refusals.unconfirmed(server_id)


async def test_a_stop_sent_again_writes_the_refusal_whose_write_failed() -> None:
    # A database outage failed the write of the Worker's UNAVAILABLE refusal of a kept
    # server's stop. Once the database is back, the next stop sent to the server writes
    # that refusal to the row whatever the Worker answers, here BUSY, so the server read
    # carries the hold the release without saving is offered for, and the record of the
    # failed write ends.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate(
        "untracked_container",
        servers=RefusalWriteFailsRepository(
            DatabaseOutageError("database unreachable")
        ),
    )
    community_id = uow.servers.by_id[server_id].community_id
    worker_id = uow.servers.by_id[server_id].assigned_worker_id
    outcomes["stop"] = CommandOutcome(
        status=worker_status("StopServer", "untracked_container"), message="refused"
    )
    stop = _stop_use_case(uow, cp)
    with pytest.raises(CommandDispatchError):
        await stop(community_id=community_id, server_id=server_id)
    await uow.servers.record_observed_state(
        server_id,
        ObservedState.STOPPED,
        _LATER + dt.timedelta(seconds=1),
        expected_worker=worker_id,
    )
    outcomes["stop"] = CommandOutcome(status=CommandStatus.BUSY, message="busy")

    with pytest.raises(CommandDispatchError):
        await stop(community_id=community_id, server_id=server_id)

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "stop", "stop"]
    stored = uow.servers.by_id[server_id]
    assert (stored.assigned_worker_id, stored.final_snapshot_refusal) == (
        worker_id,
        FinalSnapshotRefusal.UNAVAILABLE,
    )
    assert not stop.unannounced_refusals.unconfirmed(server_id)


@pytest.mark.parametrize("precondition", _HYDRATE_REFUSALS_KEEPING_THE_WORKER)
async def test_a_kept_server_is_snapshotted_once_its_hydrate_lands(
    precondition: str,
) -> None:
    # The control for the tests above: once the retried start's hydrate lands, the
    # scratch is the store's working set and the stop's final snapshot is taken.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate(precondition)
    community_id = uow.servers.by_id[server_id].community_id
    del outcomes["hydrate"]
    await _start_server(uow, cp).redispatch_start(
        community_id=community_id, server_id=server_id
    )
    outcomes["stop"] = _NOT_FOUND

    await _stop_use_case(uow, cp)(community_id=community_id, server_id=server_id)

    assert [kind for kind, _, _ in cp.dispatched] == [
        "hydrate",
        "hydrate",
        "start",
        "stop",
        "snapshot",
    ]
    assert uow.servers.by_id[server_id].assigned_worker_id is None


class _RePlacedOnAnotherWorkerDuringTheStop(FakeControlPlane):
    """The stop's answer arrives after the row was released and placed on B."""

    def __init__(self, uow: FakeUnitOfWork, other: WorkerId, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._uow = uow
        self._other = other

    async def stop(
        self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
    ) -> CommandOutcome:
        await super().stop(worker_id=worker_id, server_id=server_id, force=force)
        row = self._uow.servers.by_id[server_id]
        row.desired_state = DesiredState.RUNNING
        row.assigned_worker_id = self._other
        row.awaiting_hydrate = True
        return _NOT_FOUND


async def test_a_final_snapshot_reads_only_its_own_workers_mark() -> None:
    # The mark speaks for the placement that set it. Once the row is worker B's,
    # B's mark says nothing about worker A's scratch, so A's final snapshot is
    # still taken; the data plane fences A's publish as it does any Worker that
    # is not the assigned one. B's row is left as it is.
    community, server_id, worker_a = _ids()
    worker_b = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker_a,
        )
    )
    cp = _RePlacedOnAnotherWorkerDuringTheStop(uow, worker_b)

    await _stop_use_case(uow, cp)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert cp.dispatched == [
        ("stop", WorkerId(worker_a), ServerId(server_id)),
        ("snapshot", WorkerId(worker_a), ServerId(server_id)),
    ]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.assigned_worker_id, stored.awaiting_hydrate) == (worker_b, True)


async def test_a_kept_server_its_worker_reports_running_is_snapshotted() -> None:
    # The instance the refusal hinted at turns out live and reports running. That
    # instance's working set is what a snapshot captures from now on, as when a
    # hydrate refused INVALID_STATE adopts it, so a stop takes its final snapshot.
    uow, cp, outcomes, server_id = await _keep_on_refused_hydrate("command_in_flight")
    community_id = uow.servers.by_id[server_id].community_id
    await uow.servers.record_observed_state(
        server_id,
        ObservedState.RUNNING,
        _LATER - dt.timedelta(seconds=1),
        expected_worker=uow.servers.by_id[server_id].assigned_worker_id,
    )

    await _stop_use_case(uow, cp)(community_id=community_id, server_id=server_id)

    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate", "stop", "snapshot"]
    assert uow.servers.by_id[server_id].assigned_worker_id is None


async def test_start_refused_over_failed_stop_orphan_never_converges_running() -> None:
    # The Worker refused the START because it holds a failed-stop orphan for this id —
    # an instance whose driver Stop could not confirm termination. That process may be
    # ALIVE or already DEAD, and the Worker cannot tell which until its converger probes
    # it, so the refusal is NOT evidence the server is running. __call__ must therefore
    # not manufacture observed=running from it.
    #
    # The status comes from the contract row, not a hand-picked constant, so this
    # asserts what the Worker really answers for that precondition.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=worker_status("StartServer", "orphan_pending"),
                message="instancemanager: server has a failed-stop orphan pending "
                "termination",
            )
        },
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # A retryable contention the client can name, not the unclassified catch-all:
    # the converger is working the orphan, so this exact start succeeds later.
    assert excinfo.value.reason == "worker_busy"
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is not ObservedState.RUNNING
    # The row sits honestly diverged: the intent and the assignment stand so the
    # reconciler redispatches to the SAME Worker once the orphan is converged.
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert cp.decremented == []


async def test_redispatch_start_refused_over_orphan_never_converges_running() -> None:
    # The reconciler's replay hits the same refusal. Converging observed=running on it
    # would claim a server whose orphan may be DEAD already, on a row the reconciler
    # does not re-select.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={
            "start": CommandOutcome(
                status=worker_status("StartServer", "orphan_pending"),
                message="instancemanager: server has a failed-stop orphan pending "
                "termination",
            )
        }
    )

    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.UNKNOWN
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_redispatch_start_refused_at_hydrate_over_orphan_never_converges() -> (
    None
):
    # The orphan refuses the HYDRATE leg too, and redispatch_start's convergence arm has
    # no ``dispatch.attempted`` gate, so it converges on the code alone. The BUSY an
    # orphan answers keeps a refused hydrate out of that arm.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={
            "hydrate": CommandOutcome(
                status=worker_status("HydrateTrigger", "orphan_pending"),
                message="instancemanager: server has a failed-stop orphan pending "
                "termination",
            )
        }
    )

    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The start was never sent.
    assert [kind for kind, _, _ in cp.dispatched] == ["hydrate"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.UNKNOWN


async def test_start_failure_logs_warning_with_server_and_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A failed start dispatch turns into a CommandDispatchError; the Worker's message is
    # logged at WARN with server_id and command kind context so a failure is
    # diagnosable, while the raw message stays out of the HTTP body.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    busy = CommandOutcome(status=CommandStatus.INTERNAL, message="instance busy")
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"start": busy})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(CommandDispatchError),
    ):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    record = next(r for r in caplog.records if r.levelno == logging.WARNING)
    message = record.getMessage()
    assert "instance busy" in message
    assert "StartServer" in message
    assert str(server_id) in message


async def test_stop_failure_logs_warning_with_server_and_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    busy = CommandOutcome(status=CommandStatus.INTERNAL, message="stop refused")
    cp = FakeControlPlane(outcomes={"stop": busy})
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(CommandDispatchError),
    ):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    record = next(
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "stop refused" in r.getMessage()
    )
    message = record.getMessage()
    assert "StopServer" in message
    assert str(server_id) in message


async def test_start_compensation_decrements_only_when_revert_applies() -> None:
    # Dispatch fails, so the committed start intent is compensated. The revert
    # compare-and-set matches the still-running row, so the placement-load
    # decrement runs exactly once, symmetric with the increment.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    busy = CommandOutcome(status=CommandStatus.INTERNAL, message="boom")
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"start": busy})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == [WorkerId(worker)]


async def test_start_compensation_skips_decrement_when_revert_loses_race() -> None:
    # Dispatch fails, so the committed start intent is compensated. But a
    # concurrent stop already reverted the row to stopped before compensation
    # ran, so the revert compare-and-set matches no row. That concurrent stop
    # owns the placement-load decrement; compensation must NOT decrement again,
    # or the count would fall below the true running tally.
    community, server_id, worker = _ids()

    class _StopRacesCompensation(FakeServerRepository):
        """A concurrent stop reverts the row right before compensation reads it.

        The start commits running+assigned; on the compensation's read the row
        is mutated to stopped/unassigned, so the revert CAS (expected_from=
        running) matches no row — the lost-race signal for compensation.
        """

        def __init__(self) -> None:
            super().__init__()
            self._reads = 0

        async def get_by_id(self, server_id: ServerId) -> Server | None:
            loaded = await super().get_by_id(server_id)
            self._reads += 1
            # Reads: 1 = the start's community check, 2 and 3 = its loads before and
            # after it ensures the JAR, 4 = the re-read after the wait for the Worker's
            # uploads, 5 = the re-read before the send.
            # Right after that one, simulate the concurrent stop having reverted the
            # stored row, so the compensation's load sees it.
            if self._reads == 5:
                stored = self.by_id[server_id]
                stored.desired_state = DesiredState.STOPPED
                stored.assigned_worker_id = None
            return loaded

    uow = FakeUnitOfWork(servers=_StopRacesCompensation())
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    busy = CommandOutcome(status=CommandStatus.INTERNAL, message="boom")
    cp = FakeControlPlane(place_to=WorkerId(worker), outcomes={"start": busy})
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == []


async def test_start_lost_race_is_conflict_without_dispatch_or_count() -> None:
    # The in-memory check passes (loaded as stopped/unassigned), but a concurrent
    # start commits running+assigned before our compare-and-set runs. The CAS
    # matches no row, so we must 409 without dispatching or touching counts.
    community, server_id, winner_worker = _ids()
    placed_worker = uuid.uuid4()
    winner = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_id=winner_worker,
    )
    uow = FakeUnitOfWork(servers=_RacingServerRepository(winner=winner, reads=3))
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(placed_worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The winner's row is untouched. The placement reservation taken before the lost CAS
    # is released so the tentatively-held slot is freed.
    assert cp.dispatched == []
    assert cp.incremented == []
    assert cp.decremented == []
    assert cp.released == [(WorkerId(placed_worker), ServerId(server_id))]
    assert uow.commits == 0
    survivor = uow.servers.by_id[ServerId(server_id)]
    assert survivor.assigned_worker_id == WorkerId(winner_worker)


async def test_start_release_reservation_when_commit_raises() -> None:
    # The CAS applied but the commit itself raises (e.g. a DB error). The reservation
    # taken at placement must be released so the tentatively-held slot is not leaked: a
    # never-committed server id never enters the authoritative tally, so no reconnect
    # rebuild would reclaim it. (If the commit actually landed, releasing only
    # undercounts by one until the next rebuild — safe.)
    from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
    from tests.fleet.fakes import FakeClock as FleetFakeClock
    from tests.fleet.fakes import make_worker, register_rebuilt

    community, server_id, _ = _ids()
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(
        clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
    )
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), max_servers=1, at=_NOW)
    )
    cp = _registry_backed_control_plane(registry)

    class _FailingCommitUnitOfWork(FakeUnitOfWork):
        async def commit(self) -> None:
            raise RuntimeError("commit failed")

    uow = _FailingCommitUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(RuntimeError, match="commit failed"):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The reservation was released, so the worker's load is back to 0 and it can accept
    # a placement again.
    assert registry.list_workers()[0].assigned_count == 0


async def test_start_release_reservation_when_cancelled() -> None:
    # The start's task is cancelled at the commit await. CancelledError is a
    # BaseException, not Exception, so the release of the reservation must cover it
    # explicitly before re-raising.
    from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
    from tests.fleet.fakes import FakeClock as FleetFakeClock
    from tests.fleet.fakes import make_worker, register_rebuilt

    community, server_id, _ = _ids()
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(
        clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
    )
    register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), max_servers=1, at=_NOW)
    )
    cp = _registry_backed_control_plane(registry)

    class _CancelOnCommitUnitOfWork(FakeUnitOfWork):
        async def commit(self) -> None:
            raise asyncio.CancelledError()

    uow = _CancelOnCommitUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(asyncio.CancelledError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert registry.list_workers()[0].assigned_count == 0


async def test_start_confirms_reservation_when_cancelled_after_commit() -> None:
    # The commit lands, then the task is cancelled at the UoW ``__aexit__`` await (its
    # rollback()/close() are real suspension points outside the CAS+commit try/except).
    # The confirm runs INSIDE the transaction, right after the commit returns, so the
    # reservation is promoted to a committed assignment before the cancellation unwinds:
    # the count stays truthful (1). It must NOT be released either — the committed row
    # is real.
    from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
    from tests.fleet.fakes import FakeClock as FleetFakeClock
    from tests.fleet.fakes import make_worker, register_rebuilt

    community, server_id, _ = _ids()
    worker_uuid = uuid.uuid4()
    registry = InMemoryWorkerRegistry(
        clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
    )
    session = register_rebuilt(
        registry, make_worker(worker_id=str(worker_uuid), max_servers=1, at=_NOW)
    )
    cp = _registry_backed_control_plane(registry)

    class _CancelOnExitUnitOfWork(FakeUnitOfWork):
        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            # Cancellation delivered at the teardown await, after a successful commit.
            # The block of the start's community check commits nothing, so it closes
            # normally.
            if self.commits:
                raise asyncio.CancelledError()

    uow = _CancelOnExitUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(asyncio.CancelledError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # Confirmed, not leaked: the reservation was promoted to a committed assignment
    # (count == 1), and the reservation bucket is empty so no later set_assignment
    # rebuild would have to reclaim a stale pending entry.
    assert uow.commits == 1
    assert registry.list_workers()[0].assigned_count == 1
    assert registry.reserved_memory_mb(FleetWorkerId(str(worker_uuid))) == 0
    # An authoritative rebuild that omits this server (it has since stopped) drops the
    # count to 0 — proving the entry was a committed assignment, not a stuck
    # reservation that set_assignment can never clear. The snapshot epoch is read here
    # (after the confirm), so the confirm is not preserved and the empty tally wins.
    epoch = registry.assignment_epoch(FleetWorkerId(str(worker_uuid)))
    registry.set_assignment(FleetWorkerId(str(worker_uuid)), session, {}, epoch)
    assert registry.list_workers()[0].assigned_count == 0


async def test_two_sequential_starts_second_is_conflict() -> None:
    # The first start wins; a second start against the now-running row loses the
    # in-memory check (already running) and is a conflict — only one placement.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))
    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # Exactly one placement/dispatch happened across both attempts (the lone
    # successful start hydrates then launches).
    assert cp.dispatched == [
        ("hydrate", WorkerId(worker), ServerId(server_id)),
        ("start", WorkerId(worker), ServerId(server_id)),
    ]
    assert cp.incremented == [WorkerId(worker)]


async def test_start_compensation_failure_preserves_both_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Dispatch fails, then the compensation commit also fails. The compensation error
    # must propagate chained from the original dispatch failure so neither is masked,
    # both errors are logged, and the placement-load decrement is skipped: the DB state
    # is unknown, and a reconnect rebuild reconciles the load.
    community, server_id, worker = _ids()

    class _FailOnSecondCommit(FakeUnitOfWork):
        async def commit(self) -> None:
            self.commits += 1
            if self.commits == 2:  # the compensation commit
                raise RuntimeError("compensation commit failed")

    uow = _FailOnSecondCommit()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcome=CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom"),
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match="compensation commit failed") as excinfo,
    ):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The original dispatch failure is preserved as the chained cause.
    assert isinstance(excinfo.value.__cause__, CommandDispatchError)
    assert cp.decremented == []
    # Both the compensation error and the original dispatch failure are logged.
    record = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert record.exc_info
    assert isinstance(record.exc_info[1], RuntimeError)
    assert "boom" in record.getMessage()


async def test_start_missing_server_is_not_found() -> None:
    community, server_id, _ = _ids()
    use_case = StartServer(
        uow=FakeUnitOfWork(),
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )
    with pytest.raises(ServerNotFoundError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_start_cross_community_is_not_found() -> None:
    community, other, server_id = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=other, server_id=server_id))
    use_case = StartServer(
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )
    with pytest.raises(ServerNotFoundError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_stop_sets_stopped_dispatches_and_decrements() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.STOPPED
    # A graceful stop quiesces the process, then takes a final snapshot
    # (FR-DATA-4, FR-DATA-7).
    assert cp.dispatched == [
        ("stop", WorkerId(worker), ServerId(server_id)),
        ("snapshot", WorkerId(worker), ServerId(server_id)),
    ]
    assert cp.decremented == [WorkerId(worker)]
    # Default is graceful.
    assert cp.stop_force is False


async def test_stop_force_forwards_force_to_control_plane() -> None:
    # With force, the Worker skips the flush and the RCON stop.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        force=True,
    )

    assert cp.stop_force is True


async def test_stop_graceful_success_unassigns_and_records_stopped() -> None:
    # A graceful stop confirms the process is gone, so the assignment is cleared and
    # observed converges to stopped in the same transaction. Clearing the assignment
    # lets a later start re-place (the unassigned-only CAS).
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.assigned_worker_id is None
    assert result.observed_state is ObservedState.STOPPED
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    assert stored.observed_state is ObservedState.STOPPED
    # The placement-load decrement happens exactly once, on the desired flip -- the
    # later unassign must not double-decrement.
    assert cp.decremented == [WorkerId(worker)]


async def test_stop_then_start_succeeds() -> None:
    # Stop must unassign so the subsequent start's unassigned-only compare-and-set can
    # re-place the server.
    community, server_id, worker = _ids()
    next_worker = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    started = await StartServer(
        uow=uow,
        control_plane=FakeControlPlane(place_to=WorkerId(next_worker)),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert started.desired_state is DesiredState.RUNNING
    assert started.assigned_worker_id == WorkerId(next_worker)


async def test_stop_holds_assignment_until_final_snapshot_settles() -> None:
    # The unassign must be DELAYED until the final snapshot returns. A start that races
    # the in-flight final snapshot would otherwise re-place the server on a DIFFERENT
    # worker, whose hydrate pulls store generation N while the final (would-be N+1) is
    # still uploading -- the final progression would be missing from the booted world.
    # Holding the assignment across the snapshot keeps the unassigned-only
    # compare-and-set failing, so no cross-worker re-placement can slip in during the
    # snapshot window.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _AssertsHeldDuringSnapshot(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            # At snapshot time the row is observed=stopped but STILL assigned, so a
            # racing start's unassigned-only CAS cannot re-place it.
            row = uow.servers.by_id[server_id]
            self.assignment_at_snapshot = row.assigned_worker_id
            self.observed_at_snapshot = row.observed_state
            return await super().snapshot(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                final=final,
                hold=hold,
            )

    cp = _AssertsHeldDuringSnapshot()
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert cp.observed_at_snapshot is ObservedState.STOPPED
    assert cp.assignment_at_snapshot == WorkerId(worker)
    # Once the snapshot settled, the assignment is cleared so a later start can
    # re-place under the unassigned-only CAS.
    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None
    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]


async def test_stop_start_race_cannot_replace_until_final_snapshot_settles() -> None:
    # A start issued WHILE the final snapshot is in flight must not be able to re-place
    # the server elsewhere -- the held assignment makes its unassigned-only CAS
    # conflict. The start is only admitted once the snapshot has settled and the
    # unassign has landed.
    community, server_id, worker = _ids()
    next_worker = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _StartsDuringSnapshot(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            # A user start lands mid-snapshot. It must conflict (assignment still
            # held), NOT re-place on next_worker.
            with pytest.raises(LifecycleTransitionConflictError):
                await StartServer(
                    uow=uow,
                    control_plane=FakeControlPlane(place_to=WorkerId(next_worker)),
                    clock=FakeClock(_NOW),
                    jar_provisioner=FakeJarProvisioner(),
                    store_generation=FakeStoreGenerationReader(),
                    file_store=FakeFileStore(seed_eula=True),
                )(community_id=community_id, server_id=server_id)
            return await super().snapshot(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                final=final,
                hold=hold,
            )

    cp = _StartsDuringSnapshot()
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    # The mid-snapshot start was rejected; the row is stopped+unassigned afterward.
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id is None


async def test_stop_cancelled_mid_snapshot_holds_assignment() -> None:
    # If the stop's task is cancelled WHILE the final snapshot is in flight, the
    # dispatched snapshot keeps uploading worker-side — the proto has no command-cancel
    # and abandoning the pending future signals nothing. So the assignment must be HELD
    # (NOT released): clearing it would free the row while the upload is live, letting a
    # racing start re-place on a different worker. The row stays at (stopped, stopped,
    # assigned); the snapshot's late result or the reconciler's stale-stop arm recovers
    # it.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotCancelled(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            # The stop's task is cancelled at this await.
            raise asyncio.CancelledError

    cp = _SnapshotCancelled()
    with pytest.raises(asyncio.CancelledError):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        )(community_id=CommunityId(community), server_id=ServerId(server_id))

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_stop_final_snapshot_timeout_holds_assignment() -> None:
    # A final-snapshot dispatch TIMEOUT must HOLD the assignment, as a cancellation
    # does. A timeout means the worker session is healthy and the upload may still be in
    # flight (the API deadline only abandoned the pending future), so clearing here
    # would let a racing start re-place on a different worker mid-upload. The adapter
    # encodes the cause as ``upload_may_be_live=True`` (set from a
    # ``CommandTimedOutError`` cause); the row stays at (stopped, stopped, assigned) for
    # the late result or the stale-stop arm to recover.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotTimesOut(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            # Mirror the adapter's wrap of a CommandTimedOutError: a
            # WorkerUnavailableError flagged as upload-may-be-live, cause chained.
            try:
                raise CommandTimedOutError(str(worker_id.value))
            except CommandTimedOutError as exc:
                raise WorkerUnavailableError(
                    str(worker_id.value), upload_may_be_live=True
                ) from exc

    cp = _SnapshotTimesOut()
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    # The timeout is caught inside _final_snapshot: the stop succeeded.
    assert result.observed_state is ObservedState.STOPPED
    assert result.assigned_worker_id == WorkerId(worker)
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_stop_final_snapshot_disconnect_holds_assignment() -> None:
    # The OTHER half of the WorkerUnavailableError split. A worker DISCONNECT
    # (``WorkerNotConnectedError`` cause, ``upload_may_be_live`` False) means the worker
    # session is gone and nothing is uploading. The Worker may still hold the working
    # set and be back seconds later, so the assignment is held too, for the reconciler
    # to snapshot or release. The stop itself is done, so it answers with the server
    # stopped.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotDisconnects(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            try:
                raise WorkerNotConnectedError(str(worker_id.value))
            except WorkerNotConnectedError as exc:
                # The adapter leaves upload_may_be_live at its False default here, and
                # names the Worker not connected.
                raise WorkerUnavailableError(
                    str(worker_id.value),
                    worker_state=UnavailableWorkerState.NOT_CONNECTED,
                ) from exc

    cp = _SnapshotDisconnects()
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert result.observed_state is ObservedState.STOPPED
    assert result.assigned_worker_id == WorkerId(worker)
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(worker)


async def test_late_failed_snapshot_clears_held_assignment() -> None:
    # The snapshot dispatch timed out and HELD the row at (stopped, stopped, assigned).
    # The worker later reports a late TRANSFER_FAILED (its transfer bound aborted the
    # upload). The owning worker's late result clears the held assignment immediately —
    # no waiting on the stale-stop arm's grace window.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
    ).clear_assignment_after_late_snapshot(
        server_id=ServerId(server_id),
        worker_id=WorkerId(worker),
        outcome=CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED, message="transfer_failed"
        ),
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    # Recorded with the release, as on time.
    assert stored.final_snapshot_failure == FinalSnapshotFailure(
        reason="transfer_failed", worker_id=WorkerId(worker)
    )


async def test_a_late_failed_final_snapshot_releases_nothing_while_its_upload_is_in_flight(  # noqa: E501 - the name the issue fixes
    tmp_path: Path,
) -> None:
    # The late TRANSFER_FAILED arrives while the data plane still commits the snapshot's
    # upload. Released now, the server would be open to an at-rest edit that the commit
    # then loses to. It stays held, with nothing recorded, until the stale-stop arm
    # takes the snapshot again.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    uploads = SnapshotUploads()

    async with uploads.track(server_id, str(worker)):
        await StopServer(
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
            store_generation=StorageGenerationReader(
                storage=FsStorage(tmp_path), uploads=uploads
            ),
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="transfer_failed"
            ),
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_failure is None


async def test_late_failed_snapshot_logs_the_worker_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The Worker's failure detail is the only text that names WHY the late snapshot
    # failed — here the compose-internal data-plane URL a second-host worker was handed
    # — so the late line must carry it verbatim, as the final-snapshot and
    # periodic-snapshot failures log theirs.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    detail = (
        "instancemanager: snapshot: datatransfer: snapshot request: Post "
        '"http://api:8000/api/data-plane/communities/c/servers/s/working-set": '
        "dial tcp: lookup api on 127.0.0.11:53: no such host"
    )

    with caplog.at_level(logging.WARNING):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message=detail
            ),
        )

    assert any(detail in record.getMessage() for record in caplog.records)


async def test_late_failed_snapshot_logs_publication_as_unconfirmed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A failed CommandResult confirms only that the Worker reported a failure. The API
    # may have committed before its response was lost, so the late line must state the
    # cross-worker exposure without asserting that publication or progression loss is
    # certain, and point the operator at the authoritative snapshot rather than inviting
    # speculative recovery.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    with caplog.at_level(logging.WARNING):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED,
                message="storage backend returned 503",
            ),
        )

    assert any(
        "publication of the final snapshot is unconfirmed, so a cross-worker "
        "re-placement may lose progression since the last periodic snapshot "
        "(#845/#847). Check authoritative Storage's current snapshot before "
        "recovery: this result carries no publication receipt and cannot "
        "distinguish a failed publish from a lost publish response"
        in record.getMessage()
        for record in caplog.records
    )


async def test_late_failed_snapshot_does_not_assert_an_unobserved_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A storage outage, an auth error or a bad data-plane URL is no abort by the
    # worker's transfer bound, and naming a cause nothing observed sends the operator
    # after the wrong thing.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    with caplog.at_level(logging.WARNING):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED,
                message="storage backend returned 503",
            ),
        )

    assert not any("transfer bound" in record.getMessage() for record in caplog.records)


async def test_late_successful_snapshot_clears_held_assignment() -> None:
    # A late SUCCESS (the publish landed but the result was slow) also clears the held
    # assignment — the snapshot exists, so releasing now is exactly what the on-time
    # success path would have done.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
    ).clear_assignment_after_late_snapshot(
        server_id=ServerId(server_id),
        worker_id=WorkerId(worker),
        outcome=CommandOutcome(status=CommandStatus.OK),
    )

    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None


async def test_a_late_successful_final_snapshot_forgets_the_held_entry() -> None:
    # A final snapshot that published deleted the Worker's scratch, so the entry
    # recorded earlier in the session no longer describes it. The store's stamp records
    # the base the publish declared, which is that entry, so a start on this Worker
    # would skip the hydrate over a scratch that is gone. The on-time result forgets it
    # in the control-plane adapter; a late one forgets it here.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(held={(WorkerId(worker), ServerId(server_id)): 1})

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_assignment_after_late_snapshot(
        server_id=ServerId(server_id),
        worker_id=WorkerId(worker),
        outcome=CommandOutcome(status=CommandStatus.OK),
    )

    assert (
        cp.held_generation(worker_id=WorkerId(worker), server_id=ServerId(server_id))
        is None
    )


async def test_late_snapshot_clears_held_crashed_release() -> None:
    # A crashed release whose final snapshot timed out holds the row at (stopped,
    # crashed, assigned) -- the same hold the stopped shape gets, on the same worker,
    # for the same reason. The late CommandResult must release it too, or the row would
    # wait out the grace and then re-drive a snapshot that only hits the benign
    # working_set_absent refusal.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
    ).clear_assignment_after_late_snapshot(
        server_id=ServerId(server_id),
        worker_id=WorkerId(worker),
        outcome=CommandOutcome(status=CommandStatus.OK),
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    # The release does not rewrite the crash: it is the truth about how the process
    # ended, and the row is at rest either way.
    assert stored.observed_state is ObservedState.CRASHED


async def test_late_snapshot_from_non_owning_worker_does_not_clear() -> None:
    # A late result whose reporting worker is NOT the row's assigned worker must not
    # clear the assignment. The guarded clear matches no row (assigned_worker_id !=
    # worker_id), so the held assignment is untouched.
    community, server_id, worker = _ids()
    other_worker = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
    ).clear_assignment_after_late_snapshot(
        server_id=ServerId(server_id),
        worker_id=WorkerId(other_worker),
        outcome=CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED, message="transfer_failed"
        ),
    )

    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(worker)


async def test_late_snapshot_on_replaced_row_does_not_clear() -> None:
    # A racing start re-placed the server (desired flipped back to running) during the
    # held window. The late result must NOT clear: the held-triple pre-check fails
    # (desired is running), so the row is left intact.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
    ).clear_assignment_after_late_snapshot(
        server_id=ServerId(server_id),
        worker_id=WorkerId(worker),
        outcome=CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED, message="transfer_failed"
        ),
    )

    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(worker)


async def test_a_held_retry_of_a_late_result_keeps_a_newer_hold_on_the_same_worker() -> (  # noqa: E501 - the name the issue fixes
    None
):
    # The first attempt of a late final-snapshot result released the row, and its answer
    # was lost, so the servicer holds the result for a retry. Before the retry, a start
    # places the server on the same Worker again, and a stop holds it there: its final
    # snapshot timed out unsent. The retry answers the older hold, so it must leave this
    # newer one to its own convergence.
    community, server_id, worker = _ids()
    clock = FakeClock(_NOW)
    repo = _ReleasedThenLost()
    repo.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    fleet = _Worker(
        repo, repo.by_id[ServerId(server_id)], snapshot_timeout_seconds=0.05
    )
    failed = pb.CommandResult(
        success=False,
        error=pb.CommandError(code=pb.COMMAND_ERROR_CODE_TRANSFER_FAILED),
    )

    async def answer(
        command_id: str,
        result: pb.CommandResult | None = None,
        *,
        retry: bool = False,
    ) -> None:
        await fleet.state.resolve(
            command_id,
            fleet.fleet_id,
            pb.CommandResult(success=True) if result is None else result,
            received_at=clock.now(),
            retry=retry,
        )

    def row() -> Server:
        return repo.by_id[ServerId(server_id)]

    def stop() -> Coroutine[Any, Any, Server]:
        return StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=FakeUnitOfWork(servers=repo),
            control_plane=fleet.cp,
            clock=clock,
            stop_convergence=fleet.guard,
        )(community_id=CommunityId(community), server_id=ServerId(server_id))

    # 1. A stop's final snapshot times out, and the row is held.
    stopping = asyncio.create_task(stop())
    await answer(await fleet.next_command())  # the stop
    abandoned = await fleet.next_command()  # its final snapshot, never answered
    await asyncio.wait_for(stopping, timeout=1)
    assert row().assigned_worker_id == WorkerId(worker)

    # 2. Its late result releases the row, and the answer is lost.
    clock.set(_NOW + dt.timedelta(minutes=1))
    with pytest.raises(ConnectionResetError):
        await answer(abandoned, failed)
    assert row().assigned_worker_id is None

    # 3. A start places the server on the same Worker.
    clock.set(_NOW + dt.timedelta(minutes=2))
    starting = asyncio.create_task(
        StartServer(
            uow=FakeUnitOfWork(servers=repo),
            control_plane=fleet.cp,
            clock=clock,
            jar_provisioner=FakeJarProvisioner(),
            store_generation=FakeStoreGenerationReader(),
            file_store=FakeFileStore(seed_eula=True),
        )(community_id=CommunityId(community), server_id=ServerId(server_id))
    )
    await answer(await fleet.next_command())  # the hydrate
    await answer(await fleet.next_command())  # the start
    await asyncio.wait_for(starting, timeout=1)

    # 4. A stop holds it there. Its final snapshot times out while still queued,
    # so the session drops it unsent, as stale.
    clock.set(_NOW + dt.timedelta(minutes=3))
    stopping = asyncio.create_task(stop())
    await answer(await fleet.next_command())  # the stop
    await asyncio.wait_for(stopping, timeout=1)
    assert fleet.state.discard_if_stale(fleet.queue.get_nowait().correlation_id)
    assert row().desired_state is DesiredState.STOPPED
    assert row().observed_state is ObservedState.STOPPED
    assert row().assigned_worker_id == WorkerId(worker)
    assert row().final_snapshot_failure is None
    assert not fleet.guard.in_flight(ServerId(server_id))

    # 5. The held retry of the late result.
    await answer(abandoned, failed, retry=True)

    assert row().assigned_worker_id == WorkerId(worker)
    assert row().final_snapshot_failure is None


async def test_stop_unassigns_even_when_final_snapshot_fails() -> None:
    # A final snapshot answered TRANSFER_FAILED, with none of its upload left to commit,
    # still clears the assignment, so the server can be started again; a next start on
    # the same worker reuses the retained scratch. Placed on another worker, the server
    # may lose the progression since the last periodic snapshot.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotFails(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            return CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="empty_snapshot"
            )

    cp = _SnapshotFails()
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert result.observed_state is ObservedState.STOPPED
    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None


async def test_stop_failed_dispatch_keeps_assignment() -> None:
    # A failed stop dispatch may have left the process alive: the assignment must stick
    # so the reconciler's redispatch_stop owns convergence.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.INTERNAL, message="boom")}
    )
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)


@pytest.mark.parametrize(
    "status",
    [CommandStatus.INTERNAL, CommandStatus.BUSY],
)
async def test_stop_failed_dispatch_does_not_compensate_desired_stopped(
    status: CommandStatus,
) -> None:
    # NOT compensating a failed stop is deliberate, not an oversight. A failed answer
    # need not mean that the stop will not take effect: BUSY leaves the outcome unknown
    # (the in-flight command is typically a detached stop still confirming termination)
    # and INTERNAL can leave an orphan that terminates moments later. Reverting to
    # desired=running would arm the reconciler's start rule as soon as observed became
    # stopped and resurrect the server the operator asked to stop, so the stop intent
    # stands and redispatch_stop owns convergence. Do not "fix" this by copying
    # StartServer's compensation.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=status, message="boom")}
    )
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id == WorkerId(worker)


async def _stop_expecting_failure(
    use_case: StopServer, community: uuid.UUID, server_id: uuid.UUID
) -> None:
    with pytest.raises((CommandDispatchError, WorkerUnavailableError)):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


def _seeded_running_uow(
    community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID
) -> FakeUnitOfWork:
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    return uow


async def test_refused_stop_dispatch_is_recorded_for_the_reconciler() -> None:
    # The Worker ANSWERED, so this dispatch is settled and nothing is left in flight.
    # The record is what tells the reconciler's replay apart from a stop that may never
    # have been sent, so that the replay can run on the short grace.
    community, server_id, worker = _ids()
    uow = _seeded_running_uow(community, server_id, worker)
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.INTERNAL, message="boom")}
    )
    refusals = StopDispatchRefusals()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_refusals=refusals,
    )

    await _stop_expecting_failure(use_case, community, server_id)

    assert refusals.refused_at(ServerId(server_id)) == _NOW
    assert refusals.expired(ServerId(server_id)) is False


async def test_expired_stop_dispatch_is_recorded_as_a_refusal() -> None:
    # An EXPIRED stop was never applied and nothing of it is left in flight, so it is a
    # settled refusal like any other: the stop intent stands and the reconciler's replay
    # may run on the short refused-stop grace.
    community, server_id, worker = _ids()
    uow = _seeded_running_uow(community, server_id, worker)
    cp = FakeControlPlane(
        outcomes={
            "stop": CommandOutcome(
                status=worker_status("StopServer", "command_expired"),
                message="expired",
            )
        }
    )
    refusals = StopDispatchRefusals()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_refusals=refusals,
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == "command_expired"
    assert refusals.refused_at(ServerId(server_id)) == _NOW
    # Recorded AS expired: the reconciler keeps the short grace for it past the status
    # report that freed the lane, which a plain refusal does not get.
    assert refusals.expired(ServerId(server_id)) is True
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_expired_stop_replay_is_recorded_as_expired() -> None:
    # The reconciler's replay records its own refusal too, so an EXPIRED replay must
    # carry the same flag as an EXPIRED operator stop. Otherwise the replay's
    # report-driven lane release would cost the next tick the full grace again.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={
            "stop": CommandOutcome(
                status=worker_status("StopServer", "command_expired"),
                message="expired",
            )
        }
    )
    refusals = StopDispatchRefusals()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_refusals=refusals,
    )

    with pytest.raises(CommandDispatchError):
        await use_case.redispatch_stop(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert refusals.refused_at(ServerId(server_id)) == _NOW
    assert refusals.expired(ServerId(server_id)) is True


async def test_stale_assignment_clear_forgets_the_refusal_before_its_snapshot() -> None:
    # The clear leg's final snapshot is a dispatch that may outlive its caller, the
    # reason it drops an unrecorded stop too. A refusal left behind would describe a
    # stop the row has moved past. The fake reads the journal AT the snapshot dispatch,
    # which pins "before the dispatch".
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    refusals = StopDispatchRefusals()
    refusals.record_refusal(
        ServerId(server_id),
        outcome=CommandOutcome(status=CommandStatus.EXPIRED),
        at=_NOW - dt.timedelta(seconds=1),
    )
    seen_at_snapshot: list[dt.datetime | None] = []

    class _SnapshotReadsJournal(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            seen_at_snapshot.append(refusals.refused_at(server_id))
            return await super().snapshot(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                final=final,
                hold=hold,
            )

    cp = _SnapshotReadsJournal()
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_refusals=refusals,
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=True,
    )

    assert seen_at_snapshot == [None]
    assert refusals.refused_at(ServerId(server_id)) is None


async def test_busy_stop_dispatch_records_no_refusal() -> None:
    # BUSY is the Worker's reservation guard saying another mutating command IS in
    # flight for the id — typically its own converger resolving a failed-stop orphan.
    # The property the short grace rests on ("nothing is in flight") does not hold, so
    # the replay keeps the full grace.
    community, server_id, worker = _ids()
    uow = _seeded_running_uow(community, server_id, worker)
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.BUSY, message="busy")}
    )
    refusals = StopDispatchRefusals()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_refusals=refusals,
    )

    await _stop_expecting_failure(use_case, community, server_id)

    assert refusals.refused_at(ServerId(server_id)) is None


async def test_timed_out_stop_dispatch_clears_any_earlier_refusal() -> None:
    # A timeout is NOT the Worker answering: the API only gave up waiting, and the
    # worker may still be executing the stop. Recording nothing is not enough — an
    # earlier attempt's "settled" verdict must not be inherited, or the replay would
    # take the short grace for a command that really may be in flight.
    community, server_id, worker = _ids()
    uow = _seeded_running_uow(community, server_id, worker)
    refusals = StopDispatchRefusals()
    refusals.record_refusal(
        ServerId(server_id),
        outcome=CommandOutcome(status=CommandStatus.INTERNAL),
        at=_NOW - dt.timedelta(seconds=1),
    )
    cp = FakeControlPlane(unavailable_kinds={"stop"})
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_refusals=refusals,
    )

    await _stop_expecting_failure(use_case, community, server_id)

    assert refusals.refused_at(ServerId(server_id)) is None


async def test_stop_succeeds_even_when_final_snapshot_fails() -> None:
    # A failing final snapshot must not fail the stop itself: the server is down
    # and the stop already succeeded; the snapshot is best-effort (FR-DATA-7).
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotFails(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            return CommandOutcome(status=CommandStatus.TRANSFER_FAILED, message="boom")

    cp = _SnapshotFails()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.STOPPED
    assert ("stop", WorkerId(worker), ServerId(server_id)) in cp.dispatched
    assert ("snapshot", WorkerId(worker), ServerId(server_id)) in cp.dispatched


async def test_stop_final_snapshot_failure_logs_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # No periodic snapshot or reconciler retry follows the release, so an unconfirmed
    # publication of the final snapshot must be logged LOUD (error level), not swallowed
    # as a warning.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotFails(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            return CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="empty_snapshot"
            )

    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=_SnapshotFails(),
        clock=FakeClock(_NOW),
    )

    with caplog.at_level(logging.ERROR):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    record = next(
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "final snapshot" in r.getMessage()
    )
    assert str(server_id) in record.getMessage()


async def test_stop_final_snapshot_failure_logs_publication_as_unconfirmed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A failed CommandResult confirms only that the Worker reported a failure. The API
    # may have committed before its response was lost, so the ERROR must state the
    # cross-worker exposure without asserting that publication or progression loss is
    # certain, and point the operator at the authoritative snapshot rather than inviting
    # speculative recovery.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotFails(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            return CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED,
                message="storage backend returned 503",
            )

    with caplog.at_level(logging.ERROR):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=_SnapshotFails(),
            clock=FakeClock(_NOW),
        )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert any(
        "publication of the final snapshot is unconfirmed, so a cross-worker "
        "re-placement may lose progression since the last periodic snapshot "
        "(#845/#847). Check authoritative Storage's current snapshot before "
        "recovery: this result carries no publication receipt and cannot "
        "distinguish a failed publish from a lost publish response"
        in record.getMessage()
        for record in caplog.records
    )


# The Worker's working_set_absent refusal message, read from the shared contract table
# rather than hand-copied: the Worker test drives the real emission against that same
# declaration, so a Go-side reword cannot leave this fixture asserting against a message
# nobody emits any more. The API discriminator matches the "working dir absent" phrase
# inside it.
_WORKING_SET_ABSENT_MESSAGE = worker_message("working_set_absent.snapshot")

# The launch-time counterpart, read from the table for the same reason. Its ``%s`` is
# the working dir the Worker fills in; the discriminator keys on the phrase, never on
# the path.
_WORKING_SET_ABSENT_LAUNCH_MESSAGE = (
    worker_message("working_set_absent.launch") % "/var/lib/mcsd/scratch/s"
)


class _SnapshotServerNotFound(FakeControlPlane):
    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self.dispatched.append(("snapshot", worker_id, server_id))
        return CommandOutcome(
            status=CommandStatus.SERVER_NOT_FOUND, message=self._message
        )


async def test_stop_final_snapshot_benign_duplicate_refusal_logs_info_not_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The Worker's working_set_absent refusal means it holds no working set for the id,
    # so this dispatch could not have saved anything — not data loss. Logging the
    # final-snapshot ERROR for it would be a false alarm that trains operators to ignore
    # the line that matters, so it is an INFO. The stop still converges: the assignment
    # is cleared exactly as on a successful snapshot.
    #
    # The INFO must not CLAIM that a prior final snapshot captured the set. The Worker
    # cannot tell that from the other causes — a periodic capture that removed the
    # at-rest scratch, and an id never hydrated on this Worker at all.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = _SnapshotServerNotFound(_WORKING_SET_ABSENT_MESSAGE)
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with caplog.at_level(logging.INFO):
        result = await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert not [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "final snapshot" in r.getMessage()
    ]
    record = next(
        r
        for r in caplog.records
        if r.levelno == logging.INFO and "final snapshot" in r.getMessage()
    )
    assert str(server_id) in record.getMessage()
    assert "holds no working set" in record.getMessage()
    # The refusal settles the snapshot (nothing is uploading), so the deferred unassign
    # runs.
    assert result.assigned_worker_id is None


async def test_stop_final_snapshot_genuine_server_not_found_still_logs_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # ONLY the Worker's working_set_absent refusal is benign. A SERVER_NOT_FOUND that
    # does not carry that pinned message must keep the loud final-snapshot ERROR, with
    # publication unconfirmed.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = _SnapshotServerNotFound("instancemanager: server unknown to this worker")
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with caplog.at_level(logging.INFO):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    record = next(
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "final snapshot" in r.getMessage()
    )
    assert str(server_id) in record.getMessage()


async def test_late_failed_snapshot_logs_one_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A final snapshot that failed is logged at ERROR whether its result arrived in time
    # or late. On the late path no caller sees the failure, so this line is the API's
    # only log of it, and an operator alerting on ERROR must see it. One line for the
    # event: the release it made is in it.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    with caplog.at_level(logging.INFO):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED,
                message="storage backend returned 503",
            ),
        )

    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.levelno == logging.ERROR
    assert "final snapshot FAILED" in record.getMessage()
    assert str(server_id) in record.getMessage()


async def test_late_working_set_absent_refusal_logs_info_not_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The in-time path's one benign exception holds for a late result too. The Worker's
    # working_set_absent refusal says it holds no working set for the id, so there was
    # nothing to lose, and an ERROR for it would be a false alarm.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    with caplog.at_level(logging.INFO):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(
                status=CommandStatus.SERVER_NOT_FOUND,
                message=_WORKING_SET_ABSENT_MESSAGE,
            ),
        )

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    record = next(
        r
        for r in caplog.records
        if r.levelno == logging.INFO and "holds no working set" in r.getMessage()
    )
    assert str(server_id) in record.getMessage()


@pytest.mark.parametrize(
    ("snapshot", "cleared"),
    [
        pytest.param(CommandOutcome(status=CommandStatus.OK), True, id="published"),
        pytest.param(
            CommandOutcome(
                status=CommandStatus.SERVER_NOT_FOUND,
                message=_WORKING_SET_ABSENT_MESSAGE,
            ),
            False,
            id="nothing-held",
        ),
    ],
)
@pytest.mark.parametrize("arrives", ["in-time", "late"])
async def test_only_a_published_final_snapshot_clears_the_recorded_failure(
    arrives: str, snapshot: CommandOutcome, cleared: bool
) -> None:
    # A start that failed before the server ran keeps the earlier stop's record, which
    # the next published snapshot clears.
    community, server_id, worker = _ids()
    failure = FinalSnapshotFailure(
        reason="transfer_failed", worker_id=WorkerId(uuid.uuid4())
    )
    server = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
        worker_id=worker,
    )
    server.final_snapshot_failure = failure
    uow = FakeUnitOfWork()
    uow.servers.seed(server)
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(outcomes={"snapshot": snapshot}),
        clock=FakeClock(_NOW),
    )

    if arrives == "late":
        await stop.clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id), worker_id=WorkerId(worker), outcome=snapshot
        )
    else:
        result = await stop(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
        assert result.final_snapshot_failure == (None if cleared else failure)

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    assert stored.final_snapshot_failure == (None if cleared else failure)


async def test_stop_when_already_stopped_is_conflict() -> None:
    community, server_id, _ = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
    )
    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


# An operator stop of a row already desired=stopped but still assigned runs, now, the
# per-row convergence the reconciler runs once its grace lapses: the same action
# selection, the same use cases, no grace wait.


async def test_stop_desired_stopped_still_running_dispatches_stop_now() -> None:
    # The drain shape: drain flipped desired=stopped (and decremented the load) but
    # left the stop itself to the reconciler. The operator's stop sends it now and
    # converges the row exactly like ``redispatch_stop`` -- no second decrement.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id), force=True
    )

    assert [k for k, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert cp.stop_force is True
    assert cp.decremented == []
    assert result.desired_state is DesiredState.STOPPED
    assert result.observed_state is ObservedState.STOPPED
    assert result.assigned_worker_id is None
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id is None


async def test_stop_desired_stopped_unknown_connected_converges_via_release() -> None:
    # (stopped, unknown, assigned) on a connected Worker that no longer holds the
    # instance. The reconciler's tick would redispatch the stop, get SERVER_NOT_FOUND,
    # take the final snapshot, then release; so does this.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [k for k, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert cp.decremented == []
    assert result.assigned_worker_id is None
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id is None


async def test_stop_desired_stopped_stopped_assigned_takes_the_release_leg() -> None:
    # (stopped, stopped, assigned): the reconciler's clear_stale_assignment arm --
    # final snapshot then release, no stop dispatch.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [k for k, _, _ in cp.dispatched] == ["snapshot"]
    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None


async def test_stop_desired_stopped_unknown_disconnected_releases_offline() -> None:
    # The Worker is gone: nobody to command, so the reconciler's DB-only release. A full
    # grace after the listener started, a Worker that has not registered since is
    # released too.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        listener_started_at=_NOW - dt.timedelta(seconds=660),
        grace_seconds=660,
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert cp.dispatched == []
    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None


async def test_stop_desired_stopped_running_on_disconnected_worker_is_conflict() -> (
    None
):
    # The reconciler skips this row (the reconnect owns it), so there is no
    # convergence to expedite: the stop stays an invalid transition.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    assert cp.dispatched == []


async def test_stop_desired_stopped_running_unassigned_is_conflict() -> None:
    community, server_id, _ = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
        )
    )
    cp = FakeControlPlane()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    assert cp.dispatched == []


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN]
)
async def test_stop_of_an_unplaced_start_intent_withdraws_it_without_a_worker(
    observed: ObservedState,
) -> None:
    # A start intent no Worker holds yet (desired=running, unassigned) while the
    # reconciler retries its placement, e.g. because no Worker can take the server. The
    # stop commits desired=stopped and bumps the count, as any stop does, and sends
    # nothing: there is no Worker to tell and no placement load to drop. The observed
    # state stays as no Worker can speak for it.
    community, server_id, _ = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=observed,
        )
    )
    cp = FakeControlPlane()
    intents = StopIntentCounter()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_intents=intents,
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id is None
    assert stored.observed_state is observed
    assert result.desired_state is DesiredState.STOPPED
    assert uow.commits == 1
    assert cp.dispatched == []
    assert cp.decremented == []
    assert intents.current(ServerId(server_id)) == 1


async def test_stop_lost_race_is_conflict_without_dispatch_or_count() -> None:
    # Loaded as running+assigned (in-memory check passes), but a concurrent stop
    # commits stopped before our compare-and-set. The CAS matches no row, so we
    # 409 without dispatching or decrementing the placement load.
    community, server_id, worker = _ids()
    winner = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
        worker_id=worker,
    )
    uow = FakeUnitOfWork(servers=_RacingServerRepository(winner=winner, reads=2))
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.dispatched == []
    assert cp.decremented == []
    assert uow.commits == 0


async def test_stop_server_not_found_on_crashed_snapshots_and_keeps_crashed() -> None:
    # The direct-stop release must do what the reconciler's crashed release does,
    # because SERVER_NOT_FOUND is exactly what a Worker answers for a CRASHED instance:
    # it has dropped it from its instance map, so an operator stopping an
    # already-crashed server lands here. The Worker's retained scratch still holds the
    # crash-window world until a snapshot of the stopped server publishes, so the
    # release snapshots BEFORE clearing, and ``crashed`` stands as the truth about why
    # the server is down rather than being rewritten to a clean-looking ``stopped``.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    # Stamp the crash strictly BEFORE the clock's instant: the row must come out
    # carrying this exact stamp, and the freshness guard would ACCEPT a fresh write over
    # an older one, so a re-record cannot hide behind the guard.
    crashed_at = _NOW - dt.timedelta(minutes=5)
    seeded = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.CRASHED,
        worker_id=worker,
    )
    seeded.observed_at = crashed_at
    uow.servers.seed(seeded)
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.STOPPED
    assert result.observed_state is ObservedState.CRASHED
    # No live instance remains, so the assignment is cleared too, letting a later start
    # re-place under the unassigned-only CAS.
    assert result.assigned_worker_id is None
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.observed_state is ObservedState.CRASHED
    # The crash's OWN timestamp survives: the preserve arm writes nothing, so the
    # release never restamps the row with the release's instant. Re-recording
    # ``crashed`` at ``clock.now()`` would keep every assert above green while
    # telling the operator the server crashed when it was in fact released.
    assert stored.observed_at == crashed_at
    assert stored.assigned_worker_id is None
    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert cp.decremented == [WorkerId(worker)]


async def test_stop_server_not_found_converges_to_stopped() -> None:
    # Stopping a server the worker no longer runs: the worker holds no live instance and
    # its handleStop answers SERVER_NOT_FOUND -- not INVALID_STATE. That is a no-op
    # stop, not a failure -> converge observed to stopped and report success rather than
    # surfacing command_failed.
    #
    # The crash preservation above is NARROW on purpose. A lost crash event leaves the
    # row reading ``running`` when SERVER_NOT_FOUND arrives, and preserving THAT would
    # strand it at (stopped, running, unassigned) -- not ``is_at_rest()``. Everything
    # that is not ``crashed`` converges to ``stopped``. The snapshot leg is taken either
    # way: the retained scratch is worth capturing however the process ended.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.STOPPED
    assert result.observed_state is ObservedState.STOPPED
    assert result.assigned_worker_id is None
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id is None
    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert cp.decremented == [WorkerId(worker)]


async def test_stop_server_not_found_snapshot_timeout_holds_assignment() -> None:
    # This release leg HOLDS the assignment on a snapshot TIMEOUT, exactly as the
    # graceful stop does: the upload may still be in flight, so releasing here would let
    # a racing start re-place on a different worker mid-upload. The row is left
    # (stopped, crashed, assigned) for the late-result sink or the stale-stop arm to
    # release.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )

    class _SnapshotTimesOut(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            try:
                raise CommandTimedOutError(str(worker_id.value))
            except CommandTimedOutError as exc:
                raise WorkerUnavailableError(
                    str(worker_id.value), upload_may_be_live=True
                ) from exc

    cp = _SnapshotTimesOut(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert result.assigned_worker_id == WorkerId(worker)
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.observed_state is ObservedState.CRASHED
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_stop_server_not_found_releases_even_when_final_snapshot_fails() -> None:
    # A final snapshot answered TRANSFER_FAILED must not fail the operator's stop -- the
    # process is already gone and there is nothing left to command. The release still
    # happens (logged loud by _final_snapshot), so the server can be started again.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={
            "stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
            "snapshot": CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="boom"
            ),
        }
    )

    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert result.desired_state is DesiredState.STOPPED
    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None


async def test_stop_server_not_found_returned_entity_honest_when_write_dropped() -> (
    None
):
    # Under a same-instant clock the monotonic guard drops the convergence write (a
    # fresher StatusChange already stamped the row at the same instant). The returned
    # entity must reflect the DROPPED write -- it must not optimistically claim
    # observed=stopped / unassigned that did not land.
    #
    # The row staying ASSIGNED is deliberate: a dropped convergence leaves ``observed``
    # at whatever won, and releasing then could strand (stopped, running, unassigned),
    # which is not ``is_at_rest()``. Held instead, the row is reconcilable and the arm
    # it lands on re-runs the release. (The confirmed-stop path clears whether or not
    # its write landed, and may: the writer that beat it there reported a process the
    # Worker had just confirmed dead.)
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    seeded = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.RUNNING,
        worker_id=worker,
    )
    # A fresher StatusChange already landed at the clock's instant, so the guard
    # (observed_at <= current) drops the convergence write stamped at the same _NOW.
    seeded.observed_at = _NOW
    uow.servers.seed(seeded)
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )

    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    stored = uow.servers.by_id[ServerId(server_id)]
    # The guard dropped the write, so the row keeps its observed cache and assignment.
    assert stored.observed_state is ObservedState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    # The returned entity must agree with the row, not the optimistic mutation.
    assert result.observed_state is ObservedState.RUNNING
    assert result.assigned_worker_id == WorkerId(worker)


async def test_stop_server_not_found_then_start_succeeds() -> None:
    # The SERVER_NOT_FOUND convergence path must also unassign, so the stop -> start
    # chain succeeds after a crashed/already-gone instance.
    community, server_id, worker = _ids()
    next_worker = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(
            outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
        ),
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    started = await StartServer(
        uow=uow,
        control_plane=FakeControlPlane(place_to=WorkerId(next_worker)),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert started.desired_state is DesiredState.RUNNING
    assert started.assigned_worker_id == WorkerId(next_worker)


async def test_stop_server_not_found_does_not_unassign_re_placed_server() -> None:
    # Without an ownership assertion, a reconciler stale-clear + re-placement committing
    # between the stop dispatch and the convergence write could have the just-created
    # new placement unassigned. The expected_worker CAS prevents this: when the server
    # is no longer assigned to the original worker the convergence write is dropped
    # (applied=False).
    community, server_id, worker_a = _ids()
    worker_b = uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker_a,
        )
    )

    sid = ServerId(server_id)

    class _ReplacingControlPlane(FakeControlPlane):
        """Simulate a re-placement racing between stop dispatch and convergence."""

        async def stop(
            self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
        ) -> CommandOutcome:
            outcome = await super().stop(
                worker_id=worker_id, server_id=server_id, force=force
            )
            # Between the dispatch and the convergence write, a reconciler
            # clears the stale assignment and a new start re-places to worker B.
            s = uow.servers.by_id[sid]
            s.desired_state = DesiredState.RUNNING
            s.assigned_worker_id = WorkerId(worker_b)
            return outcome

    cp = _ReplacingControlPlane(
        outcomes={
            "stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
        }
    )
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=sid)

    stored = uow.servers.by_id[sid]
    assert stored.assigned_worker_id == WorkerId(worker_b)


@pytest.mark.parametrize(
    "status",
    [
        # A genuine dispatch failure must raise.
        CommandStatus.INTERNAL,
        # INVALID_STATE is NOT a stop-convergence trigger: the Worker's handleStop never
        # emits it, so on stop it must fail loudly rather than converge silently.
        CommandStatus.INVALID_STATE,
    ],
)
async def test_stop_other_failure_still_surfaces_command_error(
    status: CommandStatus,
) -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=status, message="boom")}
    )
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_restart_dispatches_and_keeps_running() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    result = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.desired_state is DesiredState.RUNNING
    assert cp.dispatched == [("restart", WorkerId(worker), ServerId(server_id))]


async def test_unavailable_relaunch_renders_worker_unavailable() -> None:
    # The restart stopped the server, and the relaunch's container calls timed out. No
    # branch of the restart intercepts it, so it carries the transient reason, and
    # desired=running stands for the reconciler.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={
            "restart": CommandOutcome(
                status=worker_status("RestartServer", "backend_unavailable"),
                message="instancemanager: start: backend unavailable",
            )
        }
    )
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == "worker_unavailable"
    assert uow.servers.by_id[ServerId(server_id)].desired_state is DesiredState.RUNNING


async def test_restart_lost_race_is_conflict_without_dispatch() -> None:
    # The in-memory check passes (loaded as running/assigned), but a concurrent
    # stop commits stopped before our compare-and-set runs. The CAS
    # (expected_from=running) matches no row, so we must 409 without dispatching
    # the restart (FR-SRV-2).
    community, server_id, worker = _ids()
    stopped = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.STOPPED,
        observed=ObservedState.STOPPED,
    )
    uow = FakeUnitOfWork(servers=_RacingServerRepository(winner=stopped))
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.dispatched == []
    assert uow.commits == 0


async def test_restart_of_not_running_server_is_not_running() -> None:
    # The Worker answers SERVER_NOT_FOUND when it holds no live instance for the id.
    # Surface it as not-running -- the same treatment SendServerCommand gives the same
    # outcome -- instead of letting it fall into the unclassified command_failed 409.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(outcome=CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND))
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    with pytest.raises(ServerNotRunningError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_restart_over_a_destroyed_working_set_is_not_reported_as_not_running(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The Worker's relaunch guard refuses a restart whose working set is not on its
    # disk, with SERVER_NOT_FOUND and the pinned "working dir absent" phrase. The
    # refusal is emitted AFTER the restart's own stop confirmed, so "server not running"
    # -- what the generic SERVER_NOT_FOUND arm says -- would be a statement about a
    # server this very restart just stopped, and would send the operator looking at
    # lifecycle state instead of at a scratch disk being destroyed underneath a live
    # Worker. Name it instead, and WARN: the recovery (the reconciler's
    # redispatch_start, whose start meets the same guard and is replayed with a hydrate)
    # is automatic, so without a log line the operator may not notice that a scratch was
    # destroyed.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("RestartServer", "running_working_set_absent"),
            message=_WORKING_SET_ABSENT_LAUNCH_MESSAGE,
        )
    )
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(CommandDispatchError) as excinfo,
    ):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert not isinstance(excinfo.value, ServerNotRunningError)
    assert excinfo.value.reason == "working_set_absent"
    assert any(
        "holds no working set" in r.getMessage()
        and "destroyed out of band" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
    )
    # Restart commits no desired-state change of its own beyond the compare-and-set
    # that guarded the dispatch, and this refusal adds none: the row stays
    # desired=running and assigned, which is what lets the reconciler heal it.
    assert uow.commits == 1
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_restart_over_failed_stop_orphan_names_the_orphan() -> None:
    # The Worker answers INVALID_STATE when it holds a failed-stop orphan for the id --
    # a process it could not confirm dead. That is NOT "not running": it must not raise
    # ServerNotRunningError (whose client message says the server moved), nor fall into
    # the unclassified command_failed catch-all.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=CommandStatus.INVALID_STATE,
            message=(
                "instancemanager: server has a failed-stop orphan pending termination"
            ),
        )
    )
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    assert excinfo.value.reason == "failed_stop_orphan"


async def test_command_over_failed_stop_orphan_names_the_orphan() -> None:
    # The console must not report "not running" over a process the Worker could not
    # confirm dead.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=CommandStatus.INVALID_STATE,
            message=(
                "instancemanager: server has a failed-stop orphan pending termination"
            ),
        )
    )
    use_case = SendServerCommand(uow=uow, control_plane=cp)

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            line="list",
        )
    assert excinfo.value.reason == "failed_stop_orphan"


async def test_restart_when_stopped_is_conflict() -> None:
    community, server_id, _ = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    use_case = RestartServer(
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )
    with pytest.raises(InvalidLifecycleTransitionError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )


async def test_command_forwards_when_running_and_returns_output() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.OK, output="players: 3")
    )
    use_case = SendServerCommand(uow=uow, control_plane=cp)

    output = await use_case(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        line="list",
    )

    assert output == "players: 3"
    assert cp.dispatched == [("command", WorkerId(worker), ServerId(server_id))]


async def test_command_when_not_running_is_conflict() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STARTING,
            worker_id=worker,
        )
    )
    use_case = SendServerCommand(uow=uow, control_plane=FakeControlPlane())
    with pytest.raises(ServerNotRunningError):
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            line="list",
        )


def _running_for_command() -> tuple[FakeUnitOfWork, uuid.UUID, uuid.UUID]:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    return uow, community, server_id


@pytest.mark.parametrize(
    "line",
    ["a" * MAX_CONSOLE_LINE_BYTES, "あ" * (MAX_CONSOLE_LINE_BYTES // 3)],
    ids=["ascii", "multi-byte"],
)
async def test_command_line_at_the_limit_is_dispatched(line: str) -> None:
    uow, community, server_id = _running_for_command()
    cp = FakeControlPlane(outcome=CommandOutcome(status=CommandStatus.OK, output="ok"))
    use_case = SendServerCommand(uow=uow, control_plane=cp)

    output = await use_case(
        community_id=CommunityId(community), server_id=ServerId(server_id), line=line
    )

    assert output == "ok"
    assert cp.commands == [(ServerId(server_id), line)]


@pytest.mark.parametrize(
    "line",
    ["a" * (MAX_CONSOLE_LINE_BYTES + 1), "あ" * (MAX_CONSOLE_LINE_BYTES // 3 + 1)],
    ids=["ascii", "multi-byte"],
)
async def test_command_line_past_the_limit_is_refused_undispatched(line: str) -> None:
    # The HTTP schemas refuse such a line when it is written; this is what a stored one
    # (a schedule's command or warning) meets when it runs.
    uow, community, server_id = _running_for_command()
    cp = FakeControlPlane()
    use_case = SendServerCommand(uow=uow, control_plane=cp)

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            line=line,
        )

    assert excinfo.value.reason == "console_line_too_long"
    assert cp.dispatched == []


async def test_command_dropped_by_rcon_names_the_drop() -> None:
    # The game server closed its RCON connection without replying to the command; the
    # user must be able to tell that from a dead server.
    uow, community, server_id = _running_for_command()
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("ServerCommand", "rcon_command_dropped"),
            message="instancemanager: server command: rcon: dropped",
        )
    )
    use_case = SendServerCommand(uow=uow, control_plane=cp)

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            line="list",
        )

    assert excinfo.value.reason == "command_dropped"


# What the Worker's reader says about two refusals of a server.properties, under the
# prefix each command adds. It names the file under the Worker's scratch root and never
# the file's content.
_REFUSED_PROPERTIES = {
    "symlink": (
        "serverproperties: /var/lib/mcsd/scratch/s1/server.properties is a symbolic "
        "link; refusing to follow it"
    ),
    "oversized": (
        "serverproperties: /var/lib/mcsd/scratch/s1/server.properties is larger "
        "than 4194304 bytes; refusing to read it"
    ),
}


@pytest.mark.parametrize("refusal", sorted(_REFUSED_PROPERTIES))
async def test_start_names_a_refused_server_properties(refusal: str) -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=worker_status("StartServer", "server_properties_unreadable"),
                message=(
                    "instancemanager: start: containerdriver: "
                    + _REFUSED_PROPERTIES[refusal]
                ),
            )
        },
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await _start_server(uow, cp)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == "server_properties_unreadable"


@pytest.mark.parametrize("refusal", sorted(_REFUSED_PROPERTIES))
async def test_restart_names_a_refused_server_properties(refusal: str) -> None:
    # Reached on the relaunch, after the restart's own stop (the contract row).
    uow, community, server_id = _running_for_command()
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("RestartServer", "server_properties_unreadable"),
            message="instancemanager: start: containerdriver: "
            + _REFUSED_PROPERTIES[refusal],
        )
    )
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == "server_properties_unreadable"


@pytest.mark.parametrize("refusal", sorted(_REFUSED_PROPERTIES))
async def test_command_names_a_refused_server_properties(refusal: str) -> None:
    uow, community, server_id = _running_for_command()
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("ServerCommand", "server_properties_unreadable"),
            message="instancemanager: open rcon: rcon: read server.properties: "
            + _REFUSED_PROPERTIES[refusal],
        )
    )
    use_case = SendServerCommand(uow=uow, control_plane=cp)

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            line="list",
        )

    assert excinfo.value.reason == "server_properties_unreadable"


async def test_expired_restart_names_its_own_reason() -> None:
    # The restart waited past its budget and was not applied, so the edge says so rather
    # than command_failed, which the dashboard reads as a restart that may have stopped
    # the server.
    uow, community, server_id = _running_for_command()
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("RestartServer", "command_expired"), message="x"
        )
    )
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == "command_expired"


async def test_expired_command_names_its_own_reason() -> None:
    # Not run at all, so not command_failed: that one says RCON failed and the command
    # may have run.
    uow, community, server_id = _running_for_command()
    cp = FakeControlPlane(
        outcome=CommandOutcome(
            status=worker_status("ServerCommand", "command_expired"), message="x"
        )
    )
    use_case = SendServerCommand(uow=uow, control_plane=cp)

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            line="list",
        )

    assert excinfo.value.reason == "command_expired"


def _start_server(
    uow: FakeUnitOfWork, cp: FakeControlPlane, *, store_generation: int = 0
) -> StartServer:
    return StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(generation=store_generation),
        file_store=FakeFileStore(seed_eula=True),
    )


async def test_place_and_start_assigns_an_orphan_and_dispatches() -> None:
    # desired=running with no assigned worker: place + dispatch, keeping desired.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    result = await _start_server(uow, cp).place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert result.assigned_worker_id == WorkerId(worker)
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]
    assert cp.incremented == [WorkerId(worker)]
    assert uow.servers.by_id[ServerId(server_id)].desired_state is DesiredState.RUNNING


async def test_place_and_start_releases_reservation_when_commit_raises() -> None:
    # A raising commit between the CAS and the confirm must release the reservation, not
    # leak the slot.
    community, server_id, worker = _ids()

    class _FailingCommitUnitOfWork(FakeUnitOfWork):
        async def commit(self) -> None:
            raise RuntimeError("commit failed")

    uow = _FailingCommitUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))

    with pytest.raises(RuntimeError, match="commit failed"):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.released == [(WorkerId(worker), ServerId(server_id))]
    assert cp.incremented == []


async def test_start_sources_memory_limit_from_config_as_bytes() -> None:
    # The per-server memory limit lives in the config blob as MiB; the start flow must
    # source it via the helper and convert MiB -> bytes for the wire.
    from mc_server_dashboard_api.servers.domain.memory_limit import (
        MEMORY_LIMIT_CONFIG_KEY,
    )

    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
            config={MEMORY_LIMIT_CONFIG_KEY: 2048},
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    await _start_server(uow, cp).place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert cp.start_memory_limit_bytes == 2048 * 1024 * 1024


async def test_start_sends_zero_memory_limit_when_unset() -> None:
    # No limit key -> 0 on the wire: the container has no limit and the JVM keeps its
    # default heap.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    await _start_server(uow, cp).place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert cp.start_memory_limit_bytes == 0


async def test_start_runs_a_server_without_a_limit_under_the_operator_max() -> None:
    # With memory_limit.max_mb set, a blank limit means that ceiling, not "no limit":
    # the start places the server as max_mb and sends it as the container limit. The row
    # keeps no limit of its own, so a later change of max_mb reaches its next start.
    from mc_server_dashboard_api.servers.domain.memory_limit import (
        MEMORY_LIMIT_CONFIG_KEY,
    )

    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        max_memory_limit_mb=2048,
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert cp.place_memory_limit_mb == 2048
    assert cp.start_memory_limit_bytes == 2048 * 1024 * 1024
    assert MEMORY_LIMIT_CONFIG_KEY not in uow.servers.by_id[ServerId(server_id)].config


async def test_start_clamps_a_stored_limit_above_the_operator_max(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A limit stored before the operator lowered memory_limit.max_mb starts at the max:
    # the start places the server as max_mb, sends it as the container limit, and logs
    # one WARNING. The stored value is not rewritten.
    from mc_server_dashboard_api.servers.domain.memory_limit import (
        MEMORY_LIMIT_CONFIG_KEY,
    )

    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            config={MEMORY_LIMIT_CONFIG_KEY: 4096},
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        max_memory_limit_mb=2048,
    )

    with caplog.at_level(logging.WARNING):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.place_memory_limit_mb == 2048
    assert cp.start_memory_limit_bytes == 2048 * 1024 * 1024
    messages = [r.getMessage() for r in caplog.records]
    clamps = [m for m in messages if "memory_limit.max_mb" in m]
    assert len(clamps) == 1
    assert str(server_id) in clamps[0]
    assert "4096 MiB" in clamps[0]
    assert "2048 MiB" in clamps[0]
    stored = uow.servers.by_id[ServerId(server_id)].config
    assert stored[MEMORY_LIMIT_CONFIG_KEY] == 4096


async def test_start_sources_cpu_millis_from_config() -> None:
    # The per-server CPU allocation lives in the config blob as millicores; the start
    # flow sources it via the helper and carries it as-is. No derivation (unlike the
    # memory -> -Xmx path).
    from mc_server_dashboard_api.servers.domain.cpu_allocation import (
        CPU_ALLOCATION_CONFIG_KEY,
    )

    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
            config={CPU_ALLOCATION_CONFIG_KEY: 2000},
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    await _start_server(uow, cp).place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert cp.start_cpu_millis == 2000


async def test_start_sends_zero_cpu_millis_when_unset() -> None:
    # No allocation key -> 0 on the wire, so the Worker driver applies its default
    # weight.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    await _start_server(uow, cp).place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert cp.start_cpu_millis == 0


@pytest.mark.parametrize(
    ("game_port", "seed"),
    [
        (
            30001,
            new_server_properties(game_port=30001, rcon_password="injected"),
        ),
        # A row with no assigned port has nothing to seed.
        (None, b""),
    ],
    ids=["assigned port", "no port"],
)
async def test_start_sends_the_new_server_seed_for_the_row_port(
    game_port: int | None, seed: bytes
) -> None:
    # The Worker writes the seed when the working set has no server.properties, so the
    # server binds its assigned port with RCON on.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        dataclasses.replace(
            _server(
                community_id=community,
                server_id=server_id,
                desired=DesiredState.RUNNING,
                observed=ObservedState.UNKNOWN,
                worker_id=None,
            ),
            game_port=game_port,
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker))
    use_case = dataclasses.replace(
        _start_server(uow, cp), token_generator=lambda: "injected"
    )
    await use_case.place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert cp.start_server_properties_seed == seed


@pytest.mark.parametrize(
    ("game_port", "seed"),
    [
        (
            30001,
            new_server_properties(game_port=30001, rcon_password="injected"),
        ),
        # A row with no assigned port has nothing to seed.
        (None, b""),
    ],
    ids=["assigned port", "no port"],
)
async def test_restart_sends_a_new_seed_for_the_row_port(
    game_port: int | None, seed: bytes
) -> None:
    # A restart rotates the RCON password as a start does.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        dataclasses.replace(
            _server(
                community_id=community,
                server_id=server_id,
                desired=DesiredState.RUNNING,
                observed=ObservedState.RUNNING,
                worker_id=worker,
            ),
            game_port=game_port,
        )
    )
    cp = FakeControlPlane()
    use_case = RestartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        store_generation=FakeStoreGenerationReader(),
        token_generator=lambda: "injected",
    )
    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))
    assert cp.restart_server_properties_seed == seed


async def test_place_and_start_always_hydrates_even_if_worker_holds_working_set() -> (
    None
):
    # A start (__call__) and redispatch_start apply the skip-hydrate gate to the Worker
    # they launch on. Only the reconciler's placement of an unassigned server
    # (place_and_start) ALWAYS hydrates, even when the chosen Worker reports holding the
    # working set (CONTROL_PLANE.md Section 5.1).
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )
    await _start_server(uow, cp).place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]


@pytest.mark.parametrize(
    "status", [CommandStatus.INTERNAL, CommandStatus.TRANSFER_FAILED]
)
async def test_place_and_start_pre_dispatch_failure_unassigns(
    status: CommandStatus,
) -> None:
    # A failure BEFORE the start command is sent (here a failed hydrate) must NOT flip
    # desired to stopped (the running intent is authoritative) but IS safe to unassign
    # so a later tick re-places: no start ever reached a Worker. TRANSFER_FAILED is the
    # Worker's answer once it has ruled out any instance of the server and held the id
    # through the failed transfer.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={"hydrate": CommandOutcome(status=status, message="boom")},
    )
    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id is None
    assert cp.decremented == [WorkerId(worker)]
    # The start was never sent.
    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]


async def test_place_and_start_whose_hydrate_finds_the_server_live_keeps_it() -> None:
    # The placed Worker refused the hydrate because it already runs an instance of this
    # server. Unassigning would let a later tick place the server on another Worker
    # while that instance runs. So the placement keeps the Worker, sends no start,
    # records observed=running as redispatch_start does, and returns: nothing failed,
    # and the tunnel follows the instance. The trail names the adoption, with no actor:
    # no user is behind the reconciler's placement.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
            bedrock_port=19132,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker), outcomes={"hydrate": _HYDRATE_OVER_LIVE_INSTANCE}
    )
    tunnel_sync = FakeBedrockTunnelSync()
    recorder = RecordingAuditRecorder()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
        audit=recorder,
    )

    result = await use_case.place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.observed_state is ObservedState.RUNNING
    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.observed_state is ObservedState.RUNNING
    assert stored.observed_at == _NOW
    assert cp.incremented == [WorkerId(worker)]
    assert cp.decremented == []
    assert use_case.stop_intents.current(ServerId(server_id)) == 0
    assert tunnel_sync.calls == [(ServerId(server_id), WorkerId(worker), 19132, True)]
    assert recorder.events == [
        AuditEvent(
            operation=ops.SERVER_ADOPT_INSTANCE,
            outcome=Outcome.SUCCESS,
            actor_id=None,
            community_id=community,
            target_type=ops.TARGET_SERVER,
            target_id=server_id,
        )
    ]


class _ReleasedWhileHydrating(FakeControlPlane):
    """A stop releases the row while the Worker answers the hydrate refused.

    By default the Worker already runs the server; the release lands between its answer
    and the placement's write of ``observed=running``. ``answer`` gives the hydrate
    another refusal.
    """

    def __init__(
        self,
        uow: FakeUnitOfWork,
        *,
        place_to: WorkerId,
        answer: CommandOutcome = _HYDRATE_OVER_LIVE_INSTANCE,
    ) -> None:
        super().__init__(place_to=place_to)
        self._uow = uow
        self._answer = answer

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )
        released = self._uow.servers.by_id[server_id]
        released.desired_state = DesiredState.STOPPED
        released.assigned_worker_id = None
        return self._answer


async def test_place_and_start_records_no_running_on_a_row_released_meanwhile() -> None:
    # The write of observed=running asserts the Worker it is about: once a stop released
    # the row, that row names no Worker, and running must not be recorded on it.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
            bedrock_port=19132,
        )
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=_ReleasedWhileHydrating(uow, place_to=WorkerId(worker)),
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    result = await use_case.place_and_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert result.observed_state is ObservedState.UNKNOWN
    assert uow.servers.by_id[ServerId(server_id)].observed_state is (
        ObservedState.UNKNOWN
    )
    assert tunnel_sync.calls == []


@pytest.mark.parametrize("precondition", _HYDRATE_REFUSALS_KEEPING_THE_WORKER)
async def test_place_and_start_whose_hydrate_may_meet_an_instance_keeps_it(
    precondition: str,
) -> None:
    # The placed Worker refused the hydrate with an answer that does not rule out an
    # instance of this server there, so unassigning would let a later tick place the
    # server on another Worker while that instance runs. The placement keeps this Worker
    # and sends no start. The row read running before it had a Worker, which says
    # nothing about this one, so it records observed=unknown: the reconciler then
    # retries the start here.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={"hydrate": _hydrate_refused(precondition)},
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == _REASON_FOR_REFUSED_HYDRATE[precondition]
    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.observed_state is ObservedState.UNKNOWN
    # The placement's mark still stands: the Worker has not hydrated.
    assert stored.awaiting_hydrate is True
    assert cp.decremented == []


class _HydrateGetsNoAnswer(FakeControlPlane):
    """The hydrate reached the Worker, and no answer came back."""

    def __init__(self, error: WorkerUnavailableError, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._error = error

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        self.dispatched.append(("hydrate", worker_id, server_id))
        raise self._error


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            WorkerUnavailableError(
                "w",
                upload_may_be_live=True,
                worker_state=UnavailableWorkerState.NO_ANSWER,
            ),
            id="timeout",
        ),
        pytest.param(
            WorkerUnavailableError(
                "w",
                session_ended_in_flight=True,
                worker_state=UnavailableWorkerState.NOT_CONNECTED,
            ),
            id="session-ended",
        ),
    ],
)
@pytest.mark.parametrize("entry", ["start", "placement"])
async def test_a_hydrate_that_gets_no_answer_keeps_the_worker(
    entry: str, error: WorkerUnavailableError
) -> None:
    # A hydrate that timed out, or whose session ended while it waited, may have met an
    # instance of the server on the Worker, whose answer was lost. Nothing proves that
    # none runs there, so the start or placement keeps the Worker, as for a hydrate
    # refused BUSY, and the reconciler retries the start there.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED if entry == "start" else DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=None,
        )
    )
    cp = _HydrateGetsNoAnswer(error, place_to=WorkerId(worker))
    use_case = _start_server(uow, cp)
    run = use_case if entry == "start" else use_case.place_and_start

    with pytest.raises(WorkerUnavailableError):
        await run(community_id=CommunityId(community), server_id=ServerId(server_id))

    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.desired_state, stored.assigned_worker_id) == (
        DesiredState.RUNNING,
        WorkerId(worker),
    )
    assert cp.decremented == []


async def test_place_and_start_records_no_unknown_on_a_row_released_meanwhile() -> None:
    # The write of observed=unknown asserts the Worker it is about: once a stop released
    # the row, that row names no Worker, and its observed state is left alone.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=None,
        )
    )
    cp = _ReleasedWhileHydrating(
        uow,
        place_to=WorkerId(worker),
        answer=_hydrate_refused("command_in_flight"),
    )

    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert uow.servers.by_id[ServerId(server_id)].observed_state is (
        ObservedState.STOPPED
    )


async def test_place_and_start_lost_response_keeps_assignment() -> None:
    # Hydrate succeeds, then the start command is SENT but its response is lost
    # (WorkerUnavailableError, i.e. CommandTimedOut). The Worker MAY have applied it, so
    # the assignment MUST stick (no unassign, no decrement) — the next tick redispatches
    # to the SAME Worker, never re-places on a different one. Re-placing here would
    # spawn a second live instance.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(place_to=WorkerId(worker), unavailable_kinds={"start"})
    with pytest.raises(WorkerUnavailableError):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    # Assignment retained: the started server stays on the SAME Worker.
    assert stored.assigned_worker_id == WorkerId(worker)
    assert cp.decremented == []
    # The start command was attempted (sent) before the response was lost.
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]


async def test_place_and_start_failed_start_outcome_keeps_assignment() -> None:
    # A failed START outcome (not an exception) may also reflect a partially-applied
    # command, so the assignment sticks for a same-Worker redispatch.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(status=CommandStatus.INTERNAL, message="boom")
        },
    )
    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert cp.decremented == []


async def test_place_and_start_invalid_state_outcome_keeps_assignment_and_raises() -> (
    None
):
    # place_and_start has NO INVALID_STATE convergence arm for the START leg (a refused
    # HYDRATE is converged, see the test above): unlike __call__ and redispatch_start it
    # does not read an INVALID_STATE start outcome as "already running" and record
    # observed=running. It treats it as a plain post-dispatch failure -- keep the
    # assignment for a same-Worker redispatch and RAISE. Convergence to observed=running
    # is deferred to the NEXT reconcile tick's redispatch_start path. Drive the outcome
    # off the contract row so the pin tracks the code the Worker really answers for an
    # already-running instance.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=None,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=worker_status("StartServer", "instance_running"),
                message="already running",
            )
        },
    )
    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.UNKNOWN
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert cp.decremented == []
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]


async def test_redispatch_start_replays_launch_without_increment() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    result = await _start_server(uow, cp).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]
    assert cp.incremented == []
    # Genuine success writes NO observed state: the Worker's StatusChange(running)
    # converges the cache. The seeded observed/observed_at stand.
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.CRASHED
    assert stored.observed_at is None
    assert result.observed_state is ObservedState.CRASHED


async def test_redispatch_start_skips_hydrate_when_held_generation_is_fresh() -> None:
    # A same-worker restart whose assigned Worker reports holding a generation AT LEAST
    # the store generation must NOT hydrate — the hydrate would clobber the newer
    # scratch with the last snapshot and roll the world back. Start is still dispatched.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )
    await _start_server(uow, cp, store_generation=5).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["start"]


class _RefusesFirstStartControlPlane(FakeControlPlane):
    """A Worker that answers the FIRST start with the working_set_absent refusal.

    The refusal the Worker emits when the id's working dir is not on disk: the status is
    read from the contract table, and the message carries the "working dir absent"
    phrase the API's discriminator keys on. Only the first start is refused, so a test
    can see what the API does next.
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.starts = 0

    async def start(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        server_type: ServerType,
        jar_relpath: str,
        minecraft_version: str,
        memory_limit_bytes: int,
        cpu_millis: int,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        outcome = await super().start(
            worker_id=worker_id,
            server_id=server_id,
            server_type=server_type,
            jar_relpath=jar_relpath,
            minecraft_version=minecraft_version,
            memory_limit_bytes=memory_limit_bytes,
            cpu_millis=cpu_millis,
            edits=edits,
            server_properties_seed=server_properties_seed,
        )
        self.starts += 1
        if self.starts > 1:
            return outcome
        return CommandOutcome(
            status=worker_status("StartServer", "working_set_absent"),
            message=_WORKING_SET_ABSENT_LAUNCH_MESSAGE,
        )


async def test_redispatch_start_relaunches_with_a_hydrate_when_the_set_is_absent() -> (
    None
):
    # The skip-hydrate gate said the Worker holds generation 5, but the Worker's own
    # launch-time check found no working dir and REFUSED. The API must not treat that as
    # a plain dispatch failure and leave the row diverged until the inventory happens to
    # be rebuilt: the refusal is proof the belief was wrong, so the launch is replayed
    # WITH the hydrate it skipped.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = _RefusesFirstStartControlPlane(
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )

    await _start_server(uow, cp, store_generation=5).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    # The skipped start, then the corrective hydrate and the start that follows it.
    assert [k for k, _, _ in cp.dispatched] == ["start", "hydrate", "start"]


async def test_start_relaunch_after_the_refusal_is_taken_at_most_once() -> None:
    # The corrective launch hydrates, so its start can no longer meet an absent
    # working set. Pin that the recovery is taken AT MOST ONCE — a Worker answering
    # the refusal twice must surface as a failure, not spin dispatching hydrates.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        held={(WorkerId(worker), ServerId(server_id)): 5},
        outcomes={
            "start": CommandOutcome(
                status=worker_status("StartServer", "working_set_absent"),
                message=_WORKING_SET_ABSENT_LAUNCH_MESSAGE,
            )
        },
    )

    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp, store_generation=5).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["start", "hydrate", "start"]


async def test_start_relaunches_with_a_hydrate_when_the_working_set_is_absent() -> None:
    # The user-facing start takes the same skip-hydrate decision as the reconciler's
    # redispatch, so the same inventory can mislead it. Both dispatch through
    # ``_launch``, so both recover the same way — without it a user start would fail,
    # compensate desired=stopped, and fail again on the next try, because the stale held
    # entry would still stand.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = _RefusesFirstStartControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )

    result = await StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(generation=5),
        file_store=FakeFileStore(seed_eula=True),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert [k for k, _, _ in cp.dispatched] == ["start", "hydrate", "start"]
    # The start SUCCEEDED, so the intent stands: no compensation back to stopped.
    assert result.desired_state is DesiredState.RUNNING
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(worker)


class _HydrateRunsHookControlPlane(FakeControlPlane):
    """A Worker whose hydrate runs ``during_hydrate`` before it answers.

    Stands in for what commits while a start's long hydrate is in flight: a stop intent,
    or a stop followed by a new start that placed the server on another Worker.
    """

    def __init__(self, *, during_hydrate: Callable[[], None], **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._during_hydrate = during_hydrate

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        self._during_hydrate()
        return await super().hydrate(
            worker_id=worker_id, community_id=community_id, server_id=server_id
        )


class _RefusesFirstStartWhileStopLands(
    _HydrateRunsHookControlPlane, _RefusesFirstStartControlPlane
):
    """Refuses the first start; the stop intent lands in the replay's hydrate."""


class _GenerationReadRunsHook(FakeStoreGenerationReader):
    """A store-generation read that runs ``during_read`` before it answers."""

    def __init__(self, *, during_read: Callable[[], None], generation: int) -> None:
        super().__init__(generation=generation)
        self._during_read = during_read

    async def current_stamp(
        self, *, community_id: CommunityId, server_id: ServerId
    ) -> StoreStamp:
        self._during_read()
        return await super().current_stamp(
            community_id=community_id, server_id=server_id
        )


def _stop_intent_lands(uow: FakeUnitOfWork, server_id: uuid.UUID) -> Callable[[], None]:
    # What StopServer commits first: desired=stopped, assignment kept for the final
    # snapshot. The stop owns the decrement and the release.
    def land() -> None:
        stored = uow.servers.by_id[ServerId(server_id)]
        if stored.desired_state is DesiredState.RUNNING:
            stored.desired_state = DesiredState.STOPPED

    return land


def _assert_stop_intent_kept(
    uow: FakeUnitOfWork, cp: FakeControlPlane, server_id: uuid.UUID, worker: uuid.UUID
) -> None:
    # Each caller pins its exact dispatch list itself: the replay of a refused
    # skip-hydrate start sends that start before the hydrate the stop lands in.
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id == WorkerId(worker)
    assert cp.decremented == []


async def test_start_does_not_dispatch_when_stop_intent_lands_during_hydrate() -> None:
    # The hydrate can run for minutes. A start sent after an operator stop committed
    # during it would overtake that stop: the Worker answers the stop SERVER_NOT_FOUND
    # (nothing runs yet), the stop releases the row, and the start would launch a live
    # instance under an unassigned desired=stopped row. The stop intent wins: no start
    # goes out, and the start answers the conflict without compensating (the stop owns
    # the decrement and release).
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = _HydrateRunsHookControlPlane(
        place_to=WorkerId(worker), during_hydrate=_stop_intent_lands(uow, server_id)
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server(uow, cp)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    _assert_stop_intent_kept(uow, cp, server_id, worker)


async def test_skip_hydrate_start_does_not_dispatch_when_stop_intent_lands() -> None:
    # A skip-hydrate start has no hydrate to wait for, but the generation read that
    # decides the skip runs after the start's commit, so a stop can land there too.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        held={(WorkerId(worker), ServerId(server_id)): 5},
    )
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=_GenerationReadRunsHook(
            during_read=_stop_intent_lands(uow, server_id), generation=5
        ),
        file_store=FakeFileStore(seed_eula=True),
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.dispatched == []
    _assert_stop_intent_kept(uow, cp, server_id, worker)


async def test_start_does_not_dispatch_when_the_server_was_re_placed_elsewhere() -> (
    None
):
    # Worse than a stop alone: the stop released the row and a second start placed
    # it on another Worker, all while this start's hydrate ran. This start must
    # neither launch a second live instance nor revert the newer start's intent.
    community, server_id, worker = _ids()
    other = WorkerId(uuid.uuid4())
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))

    def re_placed() -> None:
        stored = uow.servers.by_id[ServerId(server_id)]
        stored.assigned_worker_id = other

    cp = _HydrateRunsHookControlPlane(
        place_to=WorkerId(worker), during_hydrate=re_placed
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server(uow, cp)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == other
    assert cp.decremented == []


async def test_start_does_not_dispatch_when_the_server_was_deleted() -> None:
    # A stop released the row and a delete removed it while the redispatched
    # start hydrated. There is nothing left to start for, and nothing to revert.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )

    def deleted() -> None:
        del uow.servers.by_id[ServerId(server_id)]

    cp = _HydrateRunsHookControlPlane(during_hydrate=deleted)

    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server(uow, cp).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    assert ServerId(server_id) not in uow.servers.by_id
    assert cp.decremented == []


class _RepositoryFailingOneRead(FakeServerRepository):
    """A repository whose next ``get_by_id`` raises once ``fail_next_read`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_next_read = False

    async def get_by_id(self, server_id: ServerId) -> Server | None:
        if self.fail_next_read:
            self.fail_next_read = False
            raise RuntimeError("database unavailable")
        return await super().get_by_id(server_id)


async def test_start_compensates_when_the_re_read_fails() -> None:
    # The re-read before the start raises (a database error). No start went out, so this
    # is a failure before the send, like a failed hydrate: the start reverts its intent,
    # which the revert checks is still its own, and the error propagates.
    community, server_id, worker = _ids()
    repo = _RepositoryFailingOneRead()
    uow = FakeUnitOfWork(servers=repo)
    repo.seed(_server(community_id=community, server_id=server_id))

    def read_fails() -> None:
        repo.fail_next_read = True

    cp = _HydrateRunsHookControlPlane(
        place_to=WorkerId(worker), during_hydrate=read_fails
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await _start_server(uow, cp)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    stored = repo.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.assigned_worker_id is None
    assert cp.decremented == [WorkerId(worker)]


async def test_place_and_start_keeps_the_assignment_when_the_re_read_fails() -> None:
    # The same failure on the reconciler's placement. The hydrate succeeded and
    # the Worker holds the working set; only the database failed. The placement
    # keeps the row on that Worker: no start went out, and the next tick re-sends
    # it there without a second hydrate. Unassigning would only buy a placement
    # and a hydrate over again, and the running intent is not the placement's.
    community, server_id, worker = _ids()
    repo = _RepositoryFailingOneRead()
    uow = FakeUnitOfWork(servers=repo)
    repo.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
        )
    )

    def read_fails() -> None:
        repo.fail_next_read = True

    cp = _HydrateRunsHookControlPlane(
        place_to=WorkerId(worker), during_hydrate=read_fails
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    stored = repo.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)
    assert cp.decremented == []


async def test_place_and_start_does_not_dispatch_when_stop_intent_lands() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
        )
    )
    cp = _HydrateRunsHookControlPlane(
        place_to=WorkerId(worker), during_hydrate=_stop_intent_lands(uow, server_id)
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server(uow, cp).place_and_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    _assert_stop_intent_kept(uow, cp, server_id, worker)


async def test_redispatch_start_does_not_dispatch_when_stop_intent_lands() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = _HydrateRunsHookControlPlane(during_hydrate=_stop_intent_lands(uow, server_id))

    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server(uow, cp).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [k for k, _, _ in cp.dispatched] == ["hydrate"]
    _assert_stop_intent_kept(uow, cp, server_id, worker)


async def test_start_replay_does_not_dispatch_when_stop_intent_lands() -> None:
    # The replay with a hydrate waits for it before its start, so a stop can land there
    # too.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = _RefusesFirstStartWhileStopLands(
        held={(WorkerId(worker), ServerId(server_id)): 5},
        during_hydrate=_stop_intent_lands(uow, server_id),
    )

    with pytest.raises(LifecycleTransitionConflictError):
        await _start_server(uow, cp, store_generation=5).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    # The refused skip-hydrate start, then the replay's hydrate, and no second start.
    assert [k for k, _, _ in cp.dispatched] == ["start", "hydrate"]
    _assert_stop_intent_kept(uow, cp, server_id, worker)


class _LaneWorker(FakeControlPlane):
    """The Worker's per-server command lane, as far as a stop during a hydrate needs it.

    One FIFO lock stands in for the lane: commands for the server run one at a time, in
    arrival order. A stop with no live instance answers SERVER_NOT_FOUND; a start
    registers a live instance and reports ``starting`` the way the state sink writes it.
    The hydrate holds the lane until the test releases it, so a stop can land
    mid-hydrate.
    """

    def __init__(
        self, *, repo: FakeServerRepository, clock: FakeClock, place_to: WorkerId
    ) -> None:
        super().__init__(place_to=place_to)
        self._repo = repo
        self._clock = clock
        self._lane = asyncio.Lock()
        self.hydrating = asyncio.Event()
        self.release_hydrate = asyncio.Event()
        self.stop_sent = asyncio.Event()
        self.live: set[ServerId] = set()

    async def hydrate(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        timeout_seconds: float | None = None,
    ) -> CommandOutcome:
        async with self._lane:
            self.hydrating.set()
            await self.release_hydrate.wait()
            return await super().hydrate(
                worker_id=worker_id, community_id=community_id, server_id=server_id
            )

    async def stop(
        self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
    ) -> CommandOutcome:
        self.stop_sent.set()
        async with self._lane:
            await super().stop(worker_id=worker_id, server_id=server_id, force=force)
            if server_id not in self.live:
                return CommandOutcome(
                    status=worker_status("StopServer", "instance_stopped"),
                    message="instancemanager: server not running",
                )
            self.live.discard(server_id)
            return CommandOutcome(status=CommandStatus.OK)

    async def start(
        self,
        *,
        worker_id: WorkerId,
        server_id: ServerId,
        server_type: ServerType,
        jar_relpath: str,
        minecraft_version: str,
        memory_limit_bytes: int,
        cpu_millis: int,
        edits: Sequence[FileEdit] = (),
        server_properties_seed: bytes = b"",
    ) -> CommandOutcome:
        async with self._lane:
            self.live.add(server_id)
            await self._repo.record_observed_state(
                server_id,
                ObservedState.STARTING,
                self._clock.now(),
                expected_worker=worker_id,
            )
            return await super().start(
                worker_id=worker_id,
                server_id=server_id,
                server_type=server_type,
                jar_relpath=jar_relpath,
                minecraft_version=minecraft_version,
                memory_limit_bytes=memory_limit_bytes,
                cpu_millis=cpu_millis,
                edits=edits,
                server_properties_seed=server_properties_seed,
            )

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        async with self._lane:
            return await super().snapshot(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                final=final,
                hold=hold,
            )


async def test_operator_stop_during_the_start_hydrate_leaves_nothing_running() -> None:
    # The stop queues behind the hydrate, finds nothing running, and releases the row.
    # The start must not then launch an instance nobody owns.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_server(community_id=community, server_id=server_id))
    clock = FakeClock(_NOW)
    cp = _LaneWorker(repo=uow.servers, clock=clock, place_to=WorkerId(worker))

    start = asyncio.create_task(
        _start_server(uow, cp)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    )
    await cp.hydrating.wait()
    stop = asyncio.create_task(
        StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=clock,
        )(community_id=CommunityId(community), server_id=ServerId(server_id))
    )
    await cp.stop_sent.wait()
    cp.release_hydrate.set()
    started, stopped = await asyncio.gather(start, stop, return_exceptions=True)

    assert isinstance(started, LifecycleTransitionConflictError)
    assert isinstance(stopped, Server)
    assert "start" not in [k for k, _, _ in cp.dispatched]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert (
        stored.desired_state,
        stored.observed_state,
        stored.assigned_worker_id,
    ) == (DesiredState.STOPPED, ObservedState.STOPPED, None)
    assert cp.live == set()


async def test_redispatch_start_hydrates_when_held_generation_is_stale() -> None:
    # Presence at a STALE generation must hydrate: an A->B->A leftover scratch is
    # present but older than the store generation B advanced past.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        held={(WorkerId(worker), ServerId(server_id)): 3},
    )
    await _start_server(uow, cp, store_generation=8).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]


async def test_redispatch_start_hydrates_when_worker_does_not_hold_working_set() -> (
    None
):
    # The assigned Worker does NOT report holding the working set (a fresh, wiped or
    # removed scratch): hydrate then start, so a same-worker restart never silently
    # boots an empty/absent working set.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    await _start_server(uow, cp, store_generation=2).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert [k for k, _, _ in cp.dispatched] == ["hydrate", "start"]


async def test_redispatch_start_invalid_state_is_treated_as_running() -> None:
    # The worker rejects a launch on an already-running instance with INVALID_STATE
    # (hydrate/start guards). That means the server is in fact running -> the
    # divergence is resolved; do NOT flip the running intent to stopped.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.INVALID_STATE, message="running")
    )
    result = await _start_server(uow, cp).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert result.desired_state is DesiredState.RUNNING
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    # INVALID_STATE is positive evidence the instance is live, and the worker does no
    # transition, so no StatusChange need arrive to repair observed: record
    # observed=running here, on the row and the returned entity, or the reconciler
    # re-selects this divergence and redispatches. No unassign: the live instance keeps
    # its Worker.
    assert stored.observed_state is ObservedState.RUNNING
    assert stored.observed_at == _NOW
    assert stored.assigned_worker_id == WorkerId(worker)
    assert result.observed_state is ObservedState.RUNNING
    assert result.observed_at == _NOW


_CRASH = (CrashReason.FORGE_INSTALL_OUT_OF_MEMORY, "java.lang.OutOfMemoryError")

# One way a lifecycle use case converges ``observed`` off a crashed entity:
# given (community, server, worker) ids, seed the row and return the unit of
# work and the entity the use case returned.
_Converge = Callable[
    [uuid.UUID, uuid.UUID, uuid.UUID], Awaitable[tuple[FakeUnitOfWork, Server]]
]


def _seed_crashed(uow: FakeUnitOfWork, server: Server) -> None:
    server.crash_reason, server.crash_detail = _CRASH
    uow.servers.seed(server)


async def _start_answered_invalid_state(
    community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID
) -> tuple[FakeUnitOfWork, Server]:
    # An operator's start of a crashed server the Worker still runs.
    uow = FakeUnitOfWork()
    _seed_crashed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            observed=ObservedState.CRASHED,
        ),
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=CommandStatus.INVALID_STATE, message="already running"
            )
        },
    )
    result = await _start_server(uow, cp)(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    return uow, result


async def _redispatch_start_answered_invalid_state(
    community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID
) -> tuple[FakeUnitOfWork, Server]:
    # The reconciler's restart of a crashed server the Worker still runs.
    uow = FakeUnitOfWork()
    _seed_crashed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        ),
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.INVALID_STATE, message="running")
    )
    result = await _start_server(uow, cp).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    return uow, result


async def _stop_confirmed(
    community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID
) -> tuple[FakeUnitOfWork, Server]:
    # A stop the Worker confirms.
    uow = FakeUnitOfWork()
    _seed_crashed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        ),
    )
    cp = FakeControlPlane()
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))
    return uow, result


async def _stop_released_after_a_reconnect(
    community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID
) -> tuple[FakeUnitOfWork, Server]:
    # A stop answered SERVER_NOT_FOUND once the row has left crashed: the
    # Worker reconnected after the stop loaded the server, and its disconnect
    # recorded ``unknown``, which cleared the stored crash.
    uow = FakeUnitOfWork()
    _seed_crashed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        ),
    )

    class _Reconnected(FakeControlPlane):
        async def stop(
            self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
        ) -> CommandOutcome:
            row = uow.servers.by_id[server_id]
            row.observed_state = ObservedState.UNKNOWN
            row.observed_at = _NOW - dt.timedelta(minutes=1)
            row.crash_reason = row.crash_detail = None
            return await super().stop(
                worker_id=worker_id, server_id=server_id, force=force
            )

    cp = _Reconnected(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))
    return uow, result


async def _stale_stopping_released(
    community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID
) -> tuple[FakeUnitOfWork, Server]:
    # The reconciler's release of a stop wedged at ``stopping``. A stored ``stopping``
    # row never holds a crash, as every write of another state clears it, so this seed
    # is one the repository cannot produce: it pins that this site reflects its write
    # like the others.
    uow = FakeUnitOfWork()
    _seed_crashed(
        uow,
        _server(
            community_id=community,
            server_id=server_id,
            observed=ObservedState.STOPPING,
            worker_id=worker,
        ),
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=False,
    )
    return uow, result


@pytest.mark.parametrize(
    ("converge", "observed"),
    [
        (_start_answered_invalid_state, ObservedState.RUNNING),
        (_redispatch_start_answered_invalid_state, ObservedState.RUNNING),
        (_stop_confirmed, ObservedState.STOPPED),
        (_stop_released_after_a_reconnect, ObservedState.STOPPED),
        (_stale_stopping_released, ObservedState.UNKNOWN),
    ],
    ids=[
        "start",
        "redispatch-start",
        "stop",
        "stop-release",
        "stale-stopping-release",
    ],
)
async def test_convergence_off_crashed_returns_an_entity_without_the_crash(
    converge: _Converge, observed: ObservedState
) -> None:
    # The convergence write clears the stored crash, and the returned entity reads like
    # the row it wrote, so a lifecycle response never pairs a state other than crashed
    # with the crash's reason and detail.
    community, server_id, worker = _ids()

    uow, result = await converge(community, server_id, worker)

    stored = uow.servers.by_id[ServerId(server_id)]
    for entity in (stored, result):
        assert (entity.observed_state, entity.crash_reason, entity.crash_detail) == (
            observed,
            None,
            None,
        )


async def test_stop_of_a_crash_landed_in_flight_returns_the_crash() -> None:
    # A crash that lands after the stop loaded a running server is left standing by the
    # SERVER_NOT_FOUND release, and the response carries it as the row holds it, reason
    # and detail included.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    crashed_at = _NOW - dt.timedelta(minutes=1)

    class _CrashesInFlight(FakeControlPlane):
        async def stop(
            self, *, worker_id: WorkerId, server_id: ServerId, force: bool = False
        ) -> CommandOutcome:
            row = uow.servers.by_id[server_id]
            row.observed_state = ObservedState.CRASHED
            row.observed_at = crashed_at
            row.crash_reason, row.crash_detail = _CRASH
            return await super().stop(
                worker_id=worker_id, server_id=server_id, force=force
            )

    cp = _CrashesInFlight(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )

    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert (
        result.observed_state,
        result.observed_at,
        result.crash_reason,
        result.crash_detail,
    ) == (ObservedState.CRASHED, crashed_at, *_CRASH)


async def test_redispatch_start_invalid_state_returned_entity_honest_when_dropped() -> (
    None
):
    # Under a same-instant clock the freshness guard drops the observed=running
    # convergence write. The returned entity must reflect the DROPPED write, not
    # optimistically claim observed=running that did not land.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    seeded = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.UNKNOWN,
        worker_id=worker,
    )
    # A fresher write already stamped the row at the clock's instant; the guard drops
    # the equal-stamped convergence write.
    seeded.observed_at = _NOW
    uow.servers.seed(seeded)
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.INVALID_STATE, message="running")
    )

    result = await _start_server(uow, cp).redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    # The guard dropped the write, so the row keeps its observed cache.
    assert stored.observed_state is ObservedState.UNKNOWN
    # The returned entity must agree with the row, not the optimistic mutation.
    assert result.observed_state is ObservedState.UNKNOWN


async def test_redispatch_start_busy_does_not_record_observed_running() -> None:
    # BUSY: the Worker refused the start because another lifecycle command is in flight
    # for this id, or it holds a failed-stop orphan, and the outcome is UNKNOWN --
    # unlike INVALID_STATE (already-running), this is NOT positive evidence the instance
    # is live. So redispatch_start must NOT record observed=running: a raced original
    # that later FAILS would leave it on a down server. It raises instead, writing no
    # row, so the assignment + running intent stand and a later tick retries once the
    # in-flight command settles.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.BUSY, message="in flight")
    )
    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.UNKNOWN
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_redispatch_start_failure_keeps_running_intent() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.INTERNAL, message="boom")
    )
    with pytest.raises(CommandDispatchError):
        await _start_server(uow, cp).redispatch_start(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.RUNNING
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_redispatch_stop_replays_stop_without_decrement() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane()
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    # A confirmed stop takes the same post-stop final snapshot as StopServer.__call__;
    # the decrement is not repeated here.
    assert [k for k, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert cp.decremented == []
    # A confirmed stop clears the assignment so a later start can re-place it.
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None


async def test_redispatch_stop_server_not_found_unassigns() -> None:
    # SERVER_NOT_FOUND on redispatch means no live instance remains: converge by
    # clearing the assignment, same as the success path. This release is the SAME
    # sequence the direct stop takes -- the final snapshot first (the Worker's retained
    # scratch may still hold the world), then the guarded clear. A row that does not
    # read ``crashed`` converges observed to ``stopped``, deliberately narrowly (see the
    # __call__ twin).
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id is None
    assert [k for k, _, _ in cp.dispatched] == ["stop", "snapshot"]


async def test_redispatch_stop_server_not_found_on_crashed_keeps_crashed() -> None:
    # The reconciler's replay reaches SERVER_NOT_FOUND on a crashed row when the crash
    # lands between list_reconcilable and the dispatch. It must agree with the direct
    # stop and with clear_stale_assignment: snapshot the retained crash-window scratch,
    # release, and leave ``crashed`` standing.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    # Same sentinel stamp as the __call__ twin, for the same reason.
    crashed_at = _NOW - dt.timedelta(minutes=5)
    seeded = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.STOPPED,
        observed=ObservedState.CRASHED,
        worker_id=worker,
    )
    seeded.observed_at = crashed_at
    uow.servers.seed(seeded)
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND)}
    )
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert result.observed_state is ObservedState.CRASHED
    assert result.assigned_worker_id is None
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.CRASHED
    # The crash's own timestamp survives the release (see the __call__ twin).
    assert stored.observed_at == crashed_at
    assert stored.assigned_worker_id is None
    assert [k for k, _, _ in cp.dispatched] == ["stop", "snapshot"]


async def test_redispatch_stop_snf_does_not_unassign_re_placed() -> None:
    # The same race as the __call__ test above but on the redispatch_stop path. A
    # re-placement committing between the stop dispatch and the convergence write must
    # not be unassigned.
    community, server_id, worker_a = _ids()
    worker_b = uuid.uuid4()
    sid = ServerId(server_id)
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker_a,
        )
    )

    class _ReplacingControlPlane(FakeControlPlane):
        async def stop(
            self,
            *,
            worker_id: WorkerId,
            server_id: ServerId,
            force: bool = False,
        ) -> CommandOutcome:
            outcome = await super().stop(
                worker_id=worker_id,
                server_id=server_id,
                force=force,
            )
            s = uow.servers.by_id[sid]
            s.desired_state = DesiredState.RUNNING
            s.assigned_worker_id = WorkerId(worker_b)
            return outcome

    cp = _ReplacingControlPlane(
        outcomes={
            "stop": CommandOutcome(
                status=CommandStatus.SERVER_NOT_FOUND,
            ),
        }
    )
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).redispatch_stop(community_id=CommunityId(community), server_id=sid)

    stored = uow.servers.by_id[sid]
    assert stored.assigned_worker_id == WorkerId(worker_b)


async def test_redispatch_stop_takes_final_snapshot_on_success() -> None:
    # A confirmed reconciler-driven stop must take the same post-stop final snapshot
    # StopServer.__call__ takes, targeting the assigned Worker and the (community,
    # server) scope (FR-DATA-7) — otherwise the world progression since the last
    # periodic snapshot would never reach the store.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _RecordsScope(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.snapshot_scope = (worker_id, community_id, server_id)
            return await super().snapshot(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                final=final,
                hold=hold,
            )

    cp = _RecordsScope()
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert ("snapshot", WorkerId(worker), ServerId(server_id)) in cp.dispatched
    assert cp.snapshot_scope == (
        WorkerId(worker),
        CommunityId(community),
        ServerId(server_id),
    )


async def test_redispatch_stop_holds_assignment_until_final_snapshot_settles() -> None:
    # redispatch_stop must hold the assignment until the snapshot settles too, exactly
    # like StopServer.__call__ -- otherwise a reconciler-driven final stop has the same
    # cross-worker re-place race.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _AssertsHeldDuringSnapshot(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            row = uow.servers.by_id[server_id]
            self.assignment_at_snapshot = row.assigned_worker_id
            return await super().snapshot(
                worker_id=worker_id,
                community_id=community_id,
                server_id=server_id,
                final=final,
                hold=hold,
            )

    cp = _AssertsHeldDuringSnapshot()
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert cp.assignment_at_snapshot == WorkerId(worker)
    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None
    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]


async def test_redispatch_stop_final_snapshot_failure_logs_error_and_converges(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A final snapshot answered TRANSFER_FAILED must not fail the reconciler tick: the
    # stop already succeeded and the server is down. The failure is logged LOUD (error
    # level) but convergence (observed=stopped, unassigned) still lands.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    class _SnapshotFails(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            return CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED, message="empty_snapshot"
            )

    cp = _SnapshotFails()
    with caplog.at_level(logging.ERROR):
        result = await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).redispatch_stop(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert result.observed_state is ObservedState.STOPPED
    assert result.assigned_worker_id is None
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    record = next(
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "final snapshot" in r.getMessage()
    )
    assert str(server_id) in record.getMessage()


async def test_redispatch_stop_returned_entity_honest_when_observed_write_dropped() -> (
    None
):
    # Under a same-instant clock the freshness guard drops the observed=stopped
    # convergence write, so the returned entity must NOT optimistically claim stopped.
    # The deferred assignment clear is independently CAS-guarded
    # (``clear_assignment_after_final_snapshot`` matches only a still desired=stopped
    # row still assigned to this worker) and runs regardless of the dropped observed
    # write: it cannot clobber a fresher write, and skipping it would leave the row held
    # for the full grace window.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    seeded = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.STOPPED,
        observed=ObservedState.RUNNING,
        worker_id=worker,
    )
    # A fresher write already stamped the row at the clock's instant; the guard drops
    # the equal-stamped observed-convergence write.
    seeded.observed_at = _NOW
    uow.servers.seed(seeded)
    cp = FakeControlPlane()

    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    # The guard dropped the observed write, so the row keeps its observed cache, and
    # the returned entity must agree (not the optimistic mutation).
    assert stored.observed_state is ObservedState.RUNNING
    assert result.observed_state is ObservedState.RUNNING
    # The CAS-guarded clear still ran (desired=stopped + same worker), so the assignment
    # is released.
    assert stored.assigned_worker_id is None
    assert result.assigned_worker_id is None


async def test_redispatch_stop_failure_keeps_assignment() -> None:
    # A failed redispatch leaves the process possibly alive: keep the assignment so a
    # later tick retries the SAME Worker.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={"stop": CommandOutcome(status=CommandStatus.INTERNAL, message="boom")}
    )
    with pytest.raises(CommandDispatchError):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).redispatch_stop(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_a_final_snapshot_lost_to_a_session_end_is_recorded_by_its_release() -> (
    None
):
    # The disconnect marks the held row unknown, and the release after its grace is made
    # without the snapshot.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    cp = _ScriptedSnapshots([_session_ended(worker)])
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )
    c, s = CommunityId(community), ServerId(server_id)

    await stop(community_id=c, server_id=s)
    held = uow.servers.by_id[s]
    assert held.assigned_worker_id == WorkerId(worker)
    assert held.final_snapshot_failure is None

    dropped_at = _NOW + dt.timedelta(seconds=1)
    cp.end_session(WorkerId(worker), at=dropped_at)
    await uow.servers.mark_worker_servers_unknown(WorkerId(worker), dropped_at)
    released = await stop.clear_stale_assignment(
        community_id=c, server_id=s, worker_connected=False
    )

    recorded = FinalSnapshotFailure(reason="not_connected", worker_id=WorkerId(worker))
    stored = uow.servers.by_id[s]
    assert (stored.observed_state, stored.assigned_worker_id) == (
        ObservedState.UNKNOWN,
        None,
    )
    assert stored.final_snapshot_failure == recorded
    assert released.final_snapshot_failure == recorded


async def test_clear_stale_assignment_stopped_unknown_disconnected_clears() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=False,
    )
    assert result.assigned_worker_id is None
    assert cp.dispatched == []


async def test_clear_stale_assignment_stopped_unknown_connected_raises() -> None:
    # The TOCTOU guard raises InvalidLifecycleTransitionError, so the next tick will
    # redispatch_stop.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): True})
    with pytest.raises(InvalidLifecycleTransitionError):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=False,
        )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)


async def test_clear_stale_assignment_stopped_stopped_still_works() -> None:
    # The snapshot is dispatched, THEN the assignment is cleared: the generation
    # advances before a cross-worker re-placement can hydrate.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): True})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=True,
    )
    assert result.assigned_worker_id is None
    assert ("snapshot", WorkerId(worker), ServerId(server_id)) in cp.dispatched


async def test_clear_stale_assignment_stopped_stopped_disconnected_skips_snapshot() -> (
    None
):
    # The worker is gone, so no snapshot is dispatched; the assignment is still cleared.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=False,
    )
    assert result.assigned_worker_id is None
    assert cp.dispatched == []
    # The snapshot the stop owed was never taken, and the row says so.
    assert uow.servers.by_id[
        ServerId(server_id)
    ].final_snapshot_failure == FinalSnapshotFailure(
        reason="not_connected", worker_id=WorkerId(worker)
    )


async def _crash_captured(
    community: uuid.UUID, server_id: uuid.UUID, worker: uuid.UUID
) -> tuple[FakeUnitOfWork, FakeControlPlane, NothingHeld]:
    """A server crashed under a running intent, and its crash-time capture published.

    The Worker took the at-rest branch, which drops the scratch after the publish, so it
    holds nothing for the server. The stop is refused as a Worker that is gone refuses
    it.
    """

    uow = FakeUnitOfWork()
    crashed = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.CRASHED,
        worker_id=worker,
    )
    crashed.observed_at = _NOW
    uow.servers.seed(crashed)
    cp = FakeControlPlane(unavailable_kinds={"stop"})
    nothing_held = NothingHeld()
    clock = FakeClock(_NOW)
    scheduler = RunSnapshotCadenceTick(
        uow=uow,
        make_uow=lambda: uow,
        control_plane=cp,
        clock=clock,
        default_interval_seconds=3600,
        min_interval_seconds=300,
        nothing_held=nothing_held,
    )
    await scheduler.tick()
    clock.set(_NOW + dt.timedelta(hours=2))
    await scheduler.tick()
    assert cp.dispatched == [("snapshot", WorkerId(worker), ServerId(server_id))]
    return uow, cp, nothing_held


async def _stop_after_the_worker_drops(
    uow: FakeUnitOfWork,
    cp: FakeControlPlane,
    nothing_held: NothingHeld,
    *,
    community: uuid.UUID,
    server_id: uuid.UUID,
    worker: uuid.UUID,
) -> Server:
    """The Worker drops, then an operator stops the server until it is released.

    The first stop finds no Worker to send the stop to; the second runs the release at
    once.
    """

    dropped_at = _NOW + dt.timedelta(hours=3)
    cp.end_session(WorkerId(worker), at=dropped_at)
    # The teardown leaves a crashed row under a running intent as it is.
    await uow.servers.mark_worker_servers_unknown(WorkerId(worker), dropped_at)
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(dropped_at),
        nothing_held=nothing_held,
    )
    c, s = CommunityId(community), ServerId(server_id)
    with pytest.raises(WorkerUnavailableError):
        await stop(community_id=c, server_id=s)
    return await stop(community_id=c, server_id=s)


async def test_a_worker_gone_stale_stop_after_a_published_crash_capture_records_no_failure() -> (  # noqa: E501 - the name the issue fixes
    None
):
    # The Worker holds nothing the store lacks, so the release made without it owes no
    # "final save could not be confirmed" record.
    community, server_id, worker = _ids()
    uow, cp, nothing_held = await _crash_captured(community, server_id, worker)

    released = await _stop_after_the_worker_drops(
        uow, cp, nothing_held, community=community, server_id=server_id, worker=worker
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.desired_state, stored.observed_state, stored.assigned_worker_id) == (
        DesiredState.STOPPED,
        ObservedState.CRASHED,
        None,
    )
    assert stored.final_snapshot_failure is None
    assert released.final_snapshot_failure is None


async def test_a_start_since_the_crash_capture_keeps_the_worker_gone_record() -> None:
    # A start sent since the capture may have put a working set back on the Worker
    # before it could report it, so the release records the failure.
    community, server_id, worker = _ids()
    uow, cp, nothing_held = await _crash_captured(community, server_id, worker)
    start = dataclasses.replace(_start_server(uow, cp), nothing_held=nothing_held)
    await start.redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )
    assert cp.dispatched[-1] == ("start", WorkerId(worker), ServerId(server_id))
    # The row reads as it did at the capture: no report, and the hydrate landed.
    row = uow.servers.by_id[ServerId(server_id)]
    assert (row.observed_at, row.awaiting_hydrate) == (_NOW, False)

    released = await _stop_after_the_worker_drops(
        uow, cp, nothing_held, community=community, server_id=server_id, worker=worker
    )

    recorded = FinalSnapshotFailure(reason="not_connected", worker_id=WorkerId(worker))
    assert uow.servers.by_id[ServerId(server_id)].final_snapshot_failure == recorded
    assert released.final_snapshot_failure == recorded


async def test_clear_stale_assignment_snapshot_timeout_holds() -> None:
    # The snapshot times out -> raise WorkerUnavailableError, the row stays assigned so
    # the reconciler backs off.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )

    class _SnapshotTimesOut(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            try:
                raise CommandTimedOutError(str(worker_id.value))
            except CommandTimedOutError as exc:
                raise WorkerUnavailableError(
                    str(worker_id.value), upload_may_be_live=True
                ) from exc

    cp = _SnapshotTimesOut(connected={WorkerId(worker): True})
    with pytest.raises(WorkerUnavailableError) as excinfo:
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )
    # Assignment kept — the upload may still be live.
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    # The Worker is connected and has not answered yet.
    assert excinfo.value.worker_state is UnavailableWorkerState.NO_ANSWER


async def test_clear_stale_assignment_snapshot_failure_still_clears() -> None:
    # A FAILED snapshot (here TRANSFER_FAILED) is logged loud, and the clear still
    # proceeds.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        connected={WorkerId(worker): True},
        outcome=CommandOutcome(
            status=CommandStatus.TRANSFER_FAILED, message="upload failed"
        ),
    )
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=True,
    )
    assert result.assigned_worker_id is None
    assert ("snapshot", WorkerId(worker), ServerId(server_id)) in cp.dispatched
    # Recorded with the release.
    assert uow.servers.by_id[
        ServerId(server_id)
    ].final_snapshot_failure == FinalSnapshotFailure(
        reason="transfer_failed", worker_id=WorkerId(worker)
    )


async def test_clear_stale_assignment_benign_duplicate_clears(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The snapshot returns SERVER_NOT_FOUND with working_set_absent (the scratch is
    # already gone) -> the clear proceeds and logs INFO, not ERROR.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        connected={WorkerId(worker): True},
        outcome=CommandOutcome(
            status=CommandStatus.SERVER_NOT_FOUND,
            message=_WORKING_SET_ABSENT_MESSAGE,
        ),
    )
    with caplog.at_level(logging.INFO):
        result = await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )
    assert result.assigned_worker_id is None
    assert ("snapshot", WorkerId(worker), ServerId(server_id)) in cp.dispatched
    assert not [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "final snapshot" in r.getMessage()
    ]
    assert any(
        r.levelno == logging.INFO and "holds no working set" in r.getMessage()
        for r in caplog.records
    )


async def test_clear_stale_assignment_crashed_connected_snapshots_then_clears() -> None:
    # (stopped, crashed, assigned) + worker connected. The process is gone but its
    # working set may still be in the worker's retained scratch, which no final snapshot
    # has published, so re-drive it before releasing, as the (stopped, stopped) arm
    # does.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): True})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=True,
    )
    assert result.assigned_worker_id is None
    assert ("snapshot", WorkerId(worker), ServerId(server_id)) in cp.dispatched
    # No stop is re-dispatched: the process is already gone.
    assert [kind for kind, _, _ in cp.dispatched] == ["snapshot"]


async def test_clear_stale_assignment_stopped_crashed_disconnected_skips_snapshot() -> (
    None
):
    # The same row with the worker GONE — no snapshot to take, but the assignment must
    # still be released so the server can start again.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=False,
    )
    assert result.assigned_worker_id is None
    assert cp.dispatched == []


async def test_clear_stale_assignment_stopped_crashed_keeps_observed_crashed() -> None:
    # The release does not rewrite observed=crashed to stopped. The crash is the truth
    # about how the process ended and is what the operator sees; the row is already at
    # rest and, once unassigned, no longer reconcilable.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): True})
    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=True,
    )
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.CRASHED
    assert stored.assigned_worker_id is None


async def test_clear_stale_assignment_crashed_warn_says_snapshot_was_redriven(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The crashed-release WARN must say whether the final snapshot was re-driven -- what
    # decides whether the crash-window world survived -- as the stopped side does.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): True})
    with caplog.at_level(logging.WARNING):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )

    record = next(
        r for r in caplog.records if "stopped, crashed, assigned" in r.getMessage()
    )
    assert "re-drove the final snapshot" in record.getMessage()


async def test_clear_stale_assignment_crashed_warn_names_lost_crash_window(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The other half: with the worker GONE no snapshot was taken, so the WARN must say
    # the crash-window world is exposed, as the disconnected stopped side does.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.CRASHED,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    with caplog.at_level(logging.WARNING):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=False,
        )

    record = next(
        r for r in caplog.records if "stopped, crashed, assigned" in r.getMessage()
    )
    assert "not re-driven" in record.getMessage()


async def test_clear_stale_assignment_stopping_disconnected_skips_snapshot() -> None:
    # (stopped, stopping, assigned) with the worker GONE. The reconciler routes this
    # here, and the row must be accepted even though the disconnect teardown has not yet
    # rewritten stopping to unknown — it clears the registry entry BEFORE the bulk
    # observed=unknown write, so the reconciler can read "disconnected" while the row
    # still reads stopping. No snapshot: the process may still be alive (a stop that
    # failed after the worker emitted stopping), so there is no settled working set to
    # capture.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=False,
    )
    assert result.assigned_worker_id is None
    assert cp.dispatched == []


async def test_clear_stale_assignment_stopping_converges_observed_to_unknown() -> None:
    # Releasing the assignment while leaving observed=stopping would land the row at
    # (stopped, stopping, unassigned) — not is_at_rest() (file/backup/restore/delete
    # keep 409ing), matching no list_reconcilable arm (every stopped-intent arm but the
    # running one requires an assignment), and not healed by an API restart
    # (reset_unverifiable_observed_states resets only assigned rows). Converge observed
    # to unknown instead: it is what the disconnect's bulk write would have recorded,
    # the TOCTOU guard has just established the worker really is gone, and it lands the
    # SAME terminal shape the unknown leg produces — at rest, unassigned, startable.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    ).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=False,
    )
    assert result.observed_state is ObservedState.UNKNOWN
    assert result.is_at_rest()
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.UNKNOWN
    assert stored.assigned_worker_id is None
    assert stored.is_at_rest()


async def test_clear_stale_assignment_stopping_reconnected_worker_bails() -> None:
    # The same TOCTOU guard the unknown case carries. The reconciler only routes a
    # stopping row here when the worker is disconnected; if it reconnected in between,
    # bail so the next tick redispatches the stop rather than releasing an assignment
    # whose process may still be alive.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.STOPPING,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(connected={WorkerId(worker): True})
    with pytest.raises(InvalidLifecycleTransitionError):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=False,
        )
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(worker)


# A caller that found the Worker connected chose the release that takes the
# final snapshot first, or the stop first for a start that may still be
# launching. If the Worker's session ends before that is done, the row is not
# released: the release raises, and the row waits the disconnected-Worker grace
# from the drop, so a Worker back within it still gets its snapshot.


def _stale_clear(
    uow: FakeUnitOfWork, cp: FakeControlPlane, stop_intents: StopIntentCounter
) -> StopServer:
    return StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        stop_intents=stop_intents,
    )


def _assert_kept_for_a_gone_worker(
    excinfo: pytest.ExceptionInfo[WorkerUnavailableError],
    uow: FakeUnitOfWork,
    server_id: uuid.UUID,
    worker: uuid.UUID,
) -> None:
    assert excinfo.value.worker_state is UnavailableWorkerState.NOT_CONNECTED
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id == WorkerId(worker)


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED], ids=lambda s: s.value
)
async def test_a_worker_that_drops_after_step_a_keeps_its_row(
    observed: ObservedState,
) -> None:
    community, server_id, worker = _ids()
    cp = FakeControlPlane()
    uow, intents = session_ends_as_step_a_exits(cp, WorkerId(worker), at=_NOW)
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=observed,
            worker_id=worker,
        )
    )

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await _stale_clear(uow, cp, intents).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )

    assert cp.dispatched == []
    _assert_kept_for_a_gone_worker(excinfo, uow, server_id, worker)


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED], ids=lambda s: s.value
)
async def test_a_worker_that_drops_before_an_owed_stop_keeps_its_row(
    observed: ObservedState,
) -> None:
    # A start sent here may still be launching, so a connected Worker is owed a
    # stop first.
    community, server_id, worker = _ids()
    cp = FakeControlPlane()
    uow, intents = session_ends_as_step_a_exits(cp, WorkerId(worker), at=_NOW)
    intents.start_sent(ServerId(server_id))
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=observed,
            worker_id=worker,
        )
    )

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await _stale_clear(uow, cp, intents).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )

    assert cp.dispatched == []
    _assert_kept_for_a_gone_worker(excinfo, uow, server_id, worker)


@pytest.mark.parametrize(
    "observed",
    [ObservedState.STOPPED, ObservedState.CRASHED, ObservedState.UNKNOWN],
    ids=lambda s: s.value,
)
async def test_a_worker_gone_since_the_caller_found_it_connected_keeps_its_row(
    observed: ObservedState,
) -> None:
    # The session ended before Step A read the row. An unknown row is one whose
    # disconnect write landed since the caller read it stopped.
    community, server_id, worker = _ids()
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=observed,
            worker_id=worker,
        )
    )

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await _stale_clear(uow, cp, StopIntentCounter()).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )

    assert cp.dispatched == []
    _assert_kept_for_a_gone_worker(excinfo, uow, server_id, worker)


class _SessionGoneAtSnapshot(FakeControlPlane):
    """The final snapshot fails because the Worker's session is gone.

    ``ending`` is how, each the shape the adapter raises:

    - ``in-flight``: the session ended while the snapshot awaited its answer.
    - ``at-dispatch``: the session had ended before the snapshot was sent (a
      drop during ``_final_snapshot``'s own row read), so nothing was queued.
    - ``back``: a new session registered first and retired the old one's
      commands, so the Worker reads connected again by then.
    """

    def __init__(
        self, *, ending: str, outcomes: dict[str, CommandOutcome] | None = None
    ) -> None:
        super().__init__(outcomes=outcomes)
        self._ending = ending

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self.dispatched.append(("snapshot", worker_id, server_id))
        if self._ending != "back":
            self.end_session(worker_id, at=_NOW)
        raise WorkerUnavailableError(
            str(worker_id.value),
            session_ended_in_flight=self._ending != "at-dispatch",
            worker_state=UnavailableWorkerState.NOT_CONNECTED,
        )


@pytest.mark.parametrize("ending", ["in-flight", "at-dispatch", "back"])
@pytest.mark.parametrize("entry", ["reconciler", "operator"])
@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED], ids=lambda s: s.value
)
async def test_a_worker_whose_session_is_gone_at_the_snapshot_keeps_its_row(
    observed: ObservedState, entry: str, ending: str
) -> None:
    community, server_id, worker = _ids()
    cp = _SessionGoneAtSnapshot(ending=ending)
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=observed,
            worker_id=worker,
        )
    )
    stop = _stale_clear(uow, cp, StopIntentCounter())

    with pytest.raises(WorkerUnavailableError) as excinfo:
        if entry == "reconciler":
            await stop.clear_stale_assignment(
                community_id=CommunityId(community),
                server_id=ServerId(server_id),
                worker_connected=True,
            )
        else:
            await stop(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )

    assert [kind for kind, _, _ in cp.dispatched] == ["snapshot"]
    _assert_kept_for_a_gone_worker(excinfo, uow, server_id, worker)


async def test_a_snapshot_the_api_could_not_send_still_releases() -> None:
    # No data-plane URL: the snapshot never left the API, and says nothing about the
    # Worker. The release proceeds, logged loud.
    community, server_id, worker = _ids()

    class _NoDataPlane(FakeControlPlane):
        async def snapshot(
            self,
            *,
            worker_id: WorkerId,
            community_id: CommunityId,
            server_id: ServerId,
            final: bool = False,
            hold: dt.datetime | None = None,
        ) -> CommandOutcome:
            self.dispatched.append(("snapshot", worker_id, server_id))
            raise WorkerUnavailableError("data-plane transfer requested but ... unset")

    cp = _NoDataPlane()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(community_id=community, server_id=server_id, worker_id=worker)
    )

    result = await _stale_clear(uow, cp, StopIntentCounter()).clear_stale_assignment(
        community_id=CommunityId(community),
        server_id=ServerId(server_id),
        worker_connected=True,
    )

    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED], ids=lambda s: s.value
)
async def test_an_operator_stop_whose_worker_drops_after_step_a_keeps_the_row(
    observed: ObservedState,
) -> None:
    # The operator stop routes on Step A's own read of the Worker.
    community, server_id, worker = _ids()
    cp = FakeControlPlane()
    uow, intents = session_ends_as_step_a_exits(cp, WorkerId(worker), at=_NOW)
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=observed,
            worker_id=worker,
        )
    )

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await _stale_clear(uow, cp, intents)(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.dispatched == []
    _assert_kept_for_a_gone_worker(excinfo, uow, server_id, worker)


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED], ids=lambda s: s.value
)
async def test_an_operator_stop_whose_worker_drops_before_step_a_keeps_the_row(
    observed: ObservedState,
) -> None:
    # The stop found the Worker connected as it read the row. The session ends as that
    # unit of work exits, before Step A reads the row again. It is the stop's second
    # unit of work: the first is its community check, whose exit arms the hook for the
    # next one.
    community, server_id, worker = _ids()
    cp = FakeControlPlane()
    uow = ExitHookUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=observed,
            worker_id=worker,
        )
    )
    uow.arm(lambda: uow.arm(lambda: cp.end_session(WorkerId(worker), at=_NOW)))

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await _stale_clear(uow, cp, StopIntentCounter())(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert cp.dispatched == []
    _assert_kept_for_a_gone_worker(excinfo, uow, server_id, worker)


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.CRASHED], ids=lambda s: s.value
)
async def test_an_operator_stop_releases_a_worker_already_gone_at_once(
    observed: ObservedState,
) -> None:
    # The documented way to free a server from a Worker that is gone.
    community, server_id, worker = _ids()
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=observed,
            worker_id=worker,
        )
    )

    result = await _stale_clear(uow, cp, StopIntentCounter())(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert cp.dispatched == []
    assert result.assigned_worker_id is None
    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None


def _gone_with_an_upload(
    tmp_path: Path, observed: ObservedState
) -> tuple[FakeUnitOfWork, StopServer, SnapshotUploads, Server]:
    """A stopped-intent row whose Worker is gone, and the data plane's count of uploads,
    which a test fills with one from that Worker."""

    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    server = _server(
        community_id=community,
        server_id=server_id,
        observed=observed,
        worker_id=worker,
    )
    uow.servers.seed(server)
    uploads = SnapshotUploads()
    stop = StopServer(
        store_generation=StorageGenerationReader(
            storage=FsStorage(tmp_path), uploads=uploads
        ),
        uow=uow,
        control_plane=FakeControlPlane(connected={WorkerId(worker): False}),
        clock=FakeClock(_NOW),
    )
    return uow, stop, uploads, dataclasses.replace(server)


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.UNKNOWN], ids=lambda s: s.value
)
async def test_an_operator_stop_keeps_a_gone_workers_row_while_its_upload_commits(
    tmp_path: Path, observed: ObservedState
) -> None:
    # The data plane goes on committing an upload whose body it holds after the Worker's
    # session has ended. Released under it, the server is open to a write the commit
    # then loses to, with the world it was saving.
    uow, stop, uploads, before = _gone_with_an_upload(tmp_path, observed)
    assert before.assigned_worker_id is not None
    c, s = before.community_id, before.id

    async with uploads.track(s.value, str(before.assigned_worker_id.value)):
        with pytest.raises(LifecycleTransitionConflictError):
            await stop(community_id=c, server_id=s)

        assert uow.servers.by_id[s] == before
        assert uow.commits == 0

    # Once the upload has settled, the same stop releases the server.
    released = await stop(community_id=c, server_id=s)

    assert released.assigned_worker_id is None
    assert uow.servers.by_id[s].final_snapshot_failure == FinalSnapshotFailure(
        reason="not_connected", worker_id=before.assigned_worker_id
    )


@pytest.mark.parametrize(
    "observed", [ObservedState.STOPPED, ObservedState.UNKNOWN], ids=lambda s: s.value
)
async def test_the_reconciler_keeps_a_gone_workers_row_while_its_upload_commits(
    tmp_path: Path, observed: ObservedState
) -> None:
    # The reconciler's release after the grace from the drop.
    uow, stop, uploads, before = _gone_with_an_upload(tmp_path, observed)
    assert before.assigned_worker_id is not None
    c, s = before.community_id, before.id

    async with uploads.track(s.value, str(before.assigned_worker_id.value)):
        with pytest.raises(LifecycleTransitionConflictError):
            await stop.clear_stale_assignment(
                community_id=c, server_id=s, worker_connected=False
            )

        assert uow.servers.by_id[s] == before
        assert uow.commits == 0


# Once the Worker has answered a stop, the final snapshot is the last step before the
# release. If it fails because the Worker's session ended, in flight, at dispatch, or
# retired by a fast reconnect, the Worker may still hold the working set, so the row is
# kept: the reconciler snapshots it once the Worker is back, or releases it a grace
# after the drop. A plain stop answers with the server stopped and still assigned, as on
# a snapshot timeout. A convergence of a stopped intent raises instead, as the release's
# own snapshot does.

_STOP_ANSWERS = {
    "confirmed": CommandOutcome(status=CommandStatus.OK),
    "not-found": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
}
_SESSION_ENDINGS = ["in-flight", "at-dispatch", "back"]


@pytest.mark.parametrize("ending", _SESSION_ENDINGS)
@pytest.mark.parametrize("answer", list(_STOP_ANSWERS))
async def test_a_stop_whose_final_snapshot_meets_a_session_end_keeps_the_row(
    answer: str, ending: str
) -> None:
    community, server_id, worker = _ids()
    cp = _SessionGoneAtSnapshot(ending=ending, outcomes={"stop": _STOP_ANSWERS[answer]})
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    result = await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert result.observed_state is ObservedState.STOPPED
    assert result.assigned_worker_id == WorkerId(worker)
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.desired_state is DesiredState.STOPPED
    assert stored.observed_state is ObservedState.STOPPED
    assert stored.assigned_worker_id == WorkerId(worker)


# Each convergence of a stopped intent that sends the stop first: the
# reconciler's replay, an operator's stop of the same row, and the stop owed
# to a start that may still be launching, from either caller.
_STOP_CONVERGENCES = ["reconciler", "operator", "owed-stop", "owed-stop-operator"]


@pytest.mark.parametrize("ending", _SESSION_ENDINGS)
@pytest.mark.parametrize("answer", list(_STOP_ANSWERS))
@pytest.mark.parametrize("entry", _STOP_CONVERGENCES)
async def test_a_stop_convergence_whose_final_snapshot_meets_a_session_end_keeps_it(
    entry: str, answer: str, ending: str
) -> None:
    community, server_id, worker = _ids()
    cp = _SessionGoneAtSnapshot(ending=ending, outcomes={"stop": _STOP_ANSWERS[answer]})
    uow = FakeUnitOfWork()
    owed_stop = entry.startswith("owed-stop")
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            observed=ObservedState.STOPPED if owed_stop else ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    intents = StopIntentCounter()
    if owed_stop:
        intents.start_sent(ServerId(server_id))
    stop = _stale_clear(uow, cp, intents)

    with pytest.raises(WorkerUnavailableError) as excinfo:
        if entry == "reconciler":
            await stop.redispatch_stop(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )
        elif entry == "owed-stop":
            await stop.clear_stale_assignment(
                community_id=CommunityId(community),
                server_id=ServerId(server_id),
                worker_connected=True,
            )
        else:
            await stop(
                community_id=CommunityId(community), server_id=ServerId(server_id)
            )

    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]
    _assert_kept_for_a_gone_worker(excinfo, uow, server_id, worker)


def _final_snapshot_fails(failure: str, stop: CommandOutcome) -> FakeControlPlane:
    if failure == "could-not-send":
        # No data-plane URL: a bare WorkerUnavailableError that never left the
        # API and says nothing about the Worker.
        return FakeControlPlane(outcomes={"stop": stop}, unavailable_kinds={"snapshot"})
    return FakeControlPlane(
        outcomes={
            "stop": stop,
            "snapshot": CommandOutcome(status=CommandStatus.TRANSFER_FAILED),
        }
    )


@pytest.mark.parametrize("failure", ["could-not-send", "transfer-failed"])
@pytest.mark.parametrize("answer", list(_STOP_ANSWERS))
@pytest.mark.parametrize("entry", ["direct", "reconciler"])
async def test_a_stop_whose_final_snapshot_fails_otherwise_releases_and_records_it(
    entry: str, answer: str, failure: str
) -> None:
    # A snapshot that never left the API, or that failed to transfer, does not keep the
    # row. The release records the failure.
    community, server_id, worker = _ids()
    cp = _final_snapshot_fails(failure, _STOP_ANSWERS[answer])
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING if entry == "direct" else DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )
    stop = _stale_clear(uow, cp, StopIntentCounter())

    if entry == "direct":
        result = await stop(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )
    else:
        result = await stop.redispatch_stop(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert [kind for kind, _, _ in cp.dispatched] == ["stop", "snapshot"]
    assert result.assigned_worker_id is None
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    recorded = FinalSnapshotFailure(
        reason="not_sent" if failure == "could-not-send" else "transfer_failed",
        worker_id=WorkerId(worker),
    )
    assert stored.final_snapshot_failure == recorded
    assert result.final_snapshot_failure == recorded


async def test_a_final_snapshot_refused_over_corrupt_region_files_is_recorded() -> None:
    # The release records the failure, and the server also records why the Worker
    # refused it, so the page gives that recovery.
    community, server_id, worker = _ids()
    cp = FakeControlPlane(
        outcomes={
            "stop": _STOP_ANSWERS["confirmed"],
            "snapshot": CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED,
                message="snapshot refused: 1/1 region files corrupt",
                transfer_failure_reason=TransferFailureReason.WORKING_SET_CORRUPT,
            ),
        }
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    await _stale_clear(uow, cp, StopIntentCounter())(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.final_snapshot_failure == FinalSnapshotFailure(
        reason="transfer_failed", worker_id=WorkerId(worker)
    )
    assert stored.working_set_condition == WorkingSetCondition(
        reason=WorkingSetConditionReason.CORRUPT
    )


# The Worker that finds a set torn keeps it and refuses to launch it or hydrate
# over it, and a start placed on another Worker would boot the store's copy and
# leave the set behind. So the row names that Worker until a platform admin
# clears it, and no start is sent while it does.


@pytest.mark.parametrize("answered", ["in-time", "late"])
async def test_a_stop_whose_final_snapshot_finds_the_set_torn_marks_it(
    answered: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stop releases, and marks the row with the Worker that refused the snapshot
    # over the torn set and recorded its verdict. So does the result that arrives after
    # the stop stopped waiting for it: its reason crosses from the Worker's message to
    # the release.
    community, server_id, worker = _ids()
    if answered == "late":
        uow = FakeUnitOfWork()
        # Held as a stop whose final snapshot timed out leaves it.
        uow.servers.seed(
            _server(
                community_id=community,
                server_id=server_id,
                desired=DesiredState.STOPPED,
                observed=ObservedState.STOPPED,
                worker_id=worker,
            )
        )
        monkeypatch.setattr(
            late_sink_module, "SqlAlchemyUnitOfWork", lambda _factory, _events: uow
        )
        state = ControlPlaneState(
            late_snapshot_sink=ServersLateSnapshotResultSink(
                cast("async_sessionmaker[AsyncSession]", None),
                control_plane=FakeControlPlane(),
                clock=FakeClock(_NOW),
                store_generation=FakeStoreGenerationReader(),
                stop_convergence=StopConvergenceGuard(),
                unrecorded_stops=UnrecordedStops(),
                unannounced_refusals=UnannouncedRefusals(),
                bedrock_tunnel_sync=NullBedrockTunnelSync(),
            )
        )
        owner = FleetWorkerId(str(worker))
        state.register_pending("cmd-1", owner, snapshot_server_id=str(server_id))
        state.discard_pending("cmd-1")  # the stop stopped waiting
        await state.resolve(
            "cmd-1",
            owner,
            pb.CommandResult(
                success=False,
                error=pb.CommandError(
                    code=pb.COMMAND_ERROR_CODE_TRANSFER_FAILED,
                    message="snapshot refused: 1/1 region files corrupt",
                    transfer_failure_reason=(
                        pb.TRANSFER_FAILURE_REASON_WORKING_SET_CORRUPT
                    ),
                ),
            ),
            received_at=_NOW,
        )
        late = uow.servers.by_id[ServerId(server_id)]
        assert late.assigned_worker_id is None
        assert late.working_set_torn_worker_id == WorkerId(worker)
        return
    cp = FakeControlPlane(
        outcomes={
            "stop": _STOP_ANSWERS["confirmed"],
            "snapshot": CommandOutcome(
                status=CommandStatus.TRANSFER_FAILED,
                message="snapshot refused: 1/1 region files corrupt",
                transfer_failure_reason=TransferFailureReason.WORKING_SET_CORRUPT,
            ),
        }
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
        )
    )

    result = await _stale_clear(uow, cp, StopIntentCounter())(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    assert stored.working_set_torn_worker_id == WorkerId(worker)
    assert result.working_set_torn_worker_id == WorkerId(worker)


@pytest.mark.parametrize("refused", ["hydrate", "start", "restart"])
async def test_a_torn_working_set_refusal_marks_the_row_with_its_worker(
    refused: str,
) -> None:
    # The refusal of a start's hydrate, of its launch, or of a restart's
    # relaunch: the row names the Worker, and the answer is the 409 the edge
    # gives the refusal. Nothing hydrates again over the set.
    community, server_id, worker = _ids()
    kind, precondition = {
        "hydrate": ("HydrateTrigger", "working_set_torn"),
        "start": ("StartServer", "working_set_torn"),
        "restart": ("RestartServer", "running_working_set_torn"),
    }[refused]
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            refused: CommandOutcome(
                status=worker_status(kind, precondition), message="working set torn"
            )
        },
    )
    uow = FakeUnitOfWork()
    running = refused == "restart"
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING if running else DesiredState.STOPPED,
            observed=ObservedState.RUNNING if running else ObservedState.STOPPED,
            worker_id=worker if running else None,
        )
    )
    use_case = (
        RestartServer(
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
            store_generation=FakeStoreGenerationReader(),
        )
        if running
        else _start_server(uow, cp)
    )

    with pytest.raises(CommandDispatchError) as excinfo:
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.reason == "working_set_torn"
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.working_set_torn_worker_id == WorkerId(worker)
    assert [k for k, _, _ in cp.dispatched].count("hydrate") <= 1


# Releasing on a final snapshot refused BUSY or UNAVAILABLE would let the next start
# place the server on another Worker, or an at-rest write advance the store, and the
# progression the snapshot still owes would be lost. So the row keeps its Worker,
# records the refusal, and the reconciler retries the snapshot.

_REFUSALS = {
    CommandStatus.BUSY: FinalSnapshotRefusal.BUSY,
    CommandStatus.UNAVAILABLE: FinalSnapshotRefusal.UNAVAILABLE,
}

# Each way a stop reaches its final snapshot: the stop that set the intent, after
# the Worker confirmed it or answered SERVER_NOT_FOUND; the reconciler's replay
# of the stop, both ways; the reconciler's stale-stop arm; and an operator's stop
# of a row the stale-stop arm owes.
_HOLD_ENTRIES = {
    "direct-confirmed": (DesiredState.RUNNING, ObservedState.RUNNING, ["stop"]),
    "direct-not-found": (DesiredState.RUNNING, ObservedState.RUNNING, ["stop"]),
    "redispatch-confirmed": (DesiredState.STOPPED, ObservedState.RUNNING, ["stop"]),
    "redispatch-not-found": (DesiredState.STOPPED, ObservedState.RUNNING, ["stop"]),
    "stale-stop": (DesiredState.STOPPED, ObservedState.STOPPED, []),
    "operator-re-stop": (DesiredState.STOPPED, ObservedState.STOPPED, []),
}


class _ScriptedSnapshots(FakeControlPlane):
    """Answers each final snapshot with the next scripted answer.

    An answer that is an exception is raised, as the adapter raises a timeout or
    a session end. ``clock``, when given, reads ``answered_at`` once the snapshot
    has been dispatched, so a test can tell an answer's instant from the
    dispatch's.
    """

    def __init__(
        self,
        answers: list[CommandOutcome | Exception],
        *,
        stop: CommandOutcome | None = None,
        connected: dict[WorkerId, bool] | None = None,
        clock: FakeClock | None = None,
        answered_at: dt.datetime | None = None,
    ) -> None:
        super().__init__(
            outcomes=None if stop is None else {"stop": stop}, connected=connected
        )
        self._answers = answers
        self._clock = clock
        self._answered_at = answered_at

    async def snapshot(
        self,
        *,
        worker_id: WorkerId,
        community_id: CommunityId,
        server_id: ServerId,
        final: bool = False,
        hold: dt.datetime | None = None,
    ) -> CommandOutcome:
        self.dispatched.append(("snapshot", worker_id, server_id))
        if self._clock is not None and self._answered_at is not None:
            self._clock.set(self._answered_at)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _refused(code: CommandStatus) -> CommandOutcome:
    return CommandOutcome(status=code, message="a leftover container may still run")


def _timed_out(worker: uuid.UUID) -> WorkerUnavailableError:
    return WorkerUnavailableError(
        str(worker),
        upload_may_be_live=True,
        worker_state=UnavailableWorkerState.NO_ANSWER,
    )


def _session_ended(worker: uuid.UUID) -> WorkerUnavailableError:
    return WorkerUnavailableError(
        str(worker),
        session_ended_in_flight=True,
        worker_state=UnavailableWorkerState.NOT_CONNECTED,
    )


async def _enter(
    entry: str, stop: StopServer, community: uuid.UUID, server_id: uuid.UUID
) -> Server:
    c, s = CommunityId(community), ServerId(server_id)
    if entry.startswith("redispatch"):
        return await stop.redispatch_stop(community_id=c, server_id=s)
    if entry == "stale-stop":
        return await stop.clear_stale_assignment(
            community_id=c, server_id=s, worker_connected=True
        )
    return await stop(community_id=c, server_id=s)


def _held(
    community: uuid.UUID,
    server_id: uuid.UUID,
    worker: uuid.UUID,
    *,
    refusal: FinalSnapshotRefusal | None,
    observed: ObservedState = ObservedState.STOPPED,
) -> Server:
    server = _server(
        community_id=community,
        server_id=server_id,
        observed=observed,
        worker_id=worker,
    )
    server.final_snapshot_refusal = refusal
    return server


@pytest.mark.parametrize("code", list(_REFUSALS), ids=lambda c: c.value)
@pytest.mark.parametrize("entry", list(_HOLD_ENTRIES))
async def test_a_refused_final_snapshot_holds_the_row_and_records_the_refusal(
    entry: str, code: CommandStatus, caplog: pytest.LogCaptureFixture
) -> None:
    community, server_id, worker = _ids()
    desired, observed, stop_sent = _HOLD_ENTRIES[entry]
    stop_answer = CommandOutcome(
        status=(
            CommandStatus.SERVER_NOT_FOUND
            if entry.endswith("not-found")
            else CommandStatus.OK
        )
    )
    cp = _ScriptedSnapshots([_refused(code)], stop=stop_answer)
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=desired,
            observed=observed,
            worker_id=worker,
        )
    )
    stop = _stale_clear(uow, cp, StopIntentCounter())

    raised: FinalSnapshotRefusedError | None = None
    result: Server | None = None
    with caplog.at_level(logging.WARNING):
        try:
            result = await _enter(entry, stop, community, server_id)
        except FinalSnapshotRefusedError as exc:
            raised = exc

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is _REFUSALS[code]
    assert [kind for kind, _, _ in cp.dispatched] == [*stop_sent, "snapshot"]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    if entry.startswith("direct"):
        # The stop the operator asked for is done: it answers, as on a timeout.
        assert raised is None
        assert result is not None
        assert result.observed_state is ObservedState.STOPPED
        assert result.assigned_worker_id == WorkerId(worker)
        assert result.final_snapshot_refusal is _REFUSALS[code]
    else:
        # A convergence fails, so the reconciler counts the attempt (or not).
        assert raised is not None
        assert raised.status is code


@pytest.mark.parametrize("entry", ["operator-stop", "reconciler-replay"])
async def test_a_stop_refused_over_a_leftover_records_the_refusal(entry: str) -> None:
    # A Worker that tracks no instance of the server and cannot end a container it left
    # refuses the stop UNAVAILABLE, for the reason it would refuse the final snapshot.
    # An unknown row is sent the stop again on every tick and never the snapshot, so the
    # stop records the refusal, and the operator can release the server without the
    # snapshot.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=(
                DesiredState.RUNNING
                if entry == "operator-stop"
                else DesiredState.STOPPED
            ),
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
        )
    )
    cp = FakeControlPlane(
        outcomes={
            "stop": CommandOutcome(
                status=worker_status("StopServer", "untracked_container"),
                message="refused",
            )
        }
    )
    stop = _stale_clear(uow, cp, StopIntentCounter())
    c, s = CommunityId(community), ServerId(server_id)

    with pytest.raises(CommandDispatchError):
        if entry == "operator-stop":
            await stop(community_id=c, server_id=s)
        else:
            await stop.redispatch_stop(community_id=c, server_id=s)

    stored = uow.servers.by_id[s]
    assert [kind for kind, _, _ in cp.dispatched] == ["stop"]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is FinalSnapshotRefusal.UNAVAILABLE
    released = await ReleaseHeldServer(
        uow=uow,
        stop_convergence=StopConvergenceGuard(),
        unannounced_refusals=UnannouncedRefusals(),
        store_generation=FakeStoreGenerationReader(),
        bedrock_tunnel_sync=NullBedrockTunnelSync(),
    )(community_id=c, server_id=s)
    assert released.assigned_worker_id is None


@pytest.mark.parametrize("code", list(_REFUSALS), ids=lambda c: c.value)
async def test_a_refusal_is_recorded_for_the_reconciler_once_it_is_answered(
    code: CommandStatus,
) -> None:
    # A returned refusal means nothing of that snapshot is in flight, so the
    # reconciler's retry takes the short grace. The record carries the answer's
    # instant: one made before the dispatch would predate a report landing while
    # the snapshot ran.
    community, server_id, worker = _ids()
    clock = FakeClock(_NOW)
    answered_at = _NOW + dt.timedelta(seconds=7)
    cp = _ScriptedSnapshots([_refused(code)], clock=clock, answered_at=answered_at)
    uow = FakeUnitOfWork()
    uow.servers.seed(_held(community, server_id, worker, refusal=None))
    unrecorded = UnrecordedStops()

    with pytest.raises(FinalSnapshotRefusedError):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=clock,
            unrecorded_stops=unrecorded,
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )

    assert unrecorded.recorded_at(ServerId(server_id)) == answered_at


@pytest.mark.parametrize("answer", ["timed-out", "session-ended"])
async def test_a_retry_left_unanswered_keeps_the_row_and_the_refusal(
    answer: str,
) -> None:
    # The row stays held: a timed-out upload may still publish, and a Worker whose
    # session ended may be back with the working set. The refusal stays recorded: the
    # retry did not settle the snapshot it holds the row for, so only a release or a new
    # refusal changes it. Nothing records a refusal for the short grace either: the
    # session ends at the snapshot, a real drop, unlike a reconnect that retires it.
    community, server_id, worker = _ids()
    cp = (
        _ScriptedSnapshots([_timed_out(worker)])
        if answer == "timed-out"
        else _SessionGoneAtSnapshot(ending="in-flight")
    )
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _held(community, server_id, worker, refusal=FinalSnapshotRefusal.BUSY)
    )
    unrecorded = UnrecordedStops()

    with pytest.raises(WorkerUnavailableError):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=cp,
            clock=FakeClock(_NOW),
            unrecorded_stops=unrecorded,
        ).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is FinalSnapshotRefusal.BUSY
    assert unrecorded.recorded_at(ServerId(server_id)) is None


async def test_a_refused_retry_records_the_refusal_again() -> None:
    community, server_id, worker = _ids()
    cp = _ScriptedSnapshots([_refused(CommandStatus.UNAVAILABLE)])
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _held(community, server_id, worker, refusal=FinalSnapshotRefusal.BUSY)
    )

    with pytest.raises(FinalSnapshotRefusedError):
        await _stale_clear(uow, cp, StopIntentCounter()).clear_stale_assignment(
            community_id=CommunityId(community),
            server_id=ServerId(server_id),
            worker_connected=True,
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is FinalSnapshotRefusal.UNAVAILABLE


_REFUSAL_WRITE_FAILED = "could not record the final-snapshot refusal"


@pytest.mark.parametrize("code", list(_REFUSALS), ids=lambda c: c.value)
@pytest.mark.parametrize("entry", list(_HOLD_ENTRIES))
async def test_a_failed_write_of_the_refusal_keeps_the_refusal_s_answer(
    entry: str, code: CommandStatus, caplog: pytest.LogCaptureFixture
) -> None:
    # The write only marks the row. Its failure must not replace the refusal, which
    # decides what the caller does: the stop that set the intent still answers, an
    # operator's re-stop answers 409 final_snapshot_refused rather than 500, and the
    # reconciler classifies the refusal. The row is held all the same, and the next
    # refused retry records the refusal.
    community, server_id, worker = _ids()
    desired, observed, stop_sent = _HOLD_ENTRIES[entry]
    stop_answer = CommandOutcome(
        status=(
            CommandStatus.SERVER_NOT_FOUND
            if entry.endswith("not-found")
            else CommandStatus.OK
        )
    )
    cp = _ScriptedSnapshots([_refused(code)], stop=stop_answer)
    repo = RefusalWriteFailsRepository(DatabaseOutageError("database unreachable"))
    repo.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=desired,
            observed=observed,
            worker_id=worker,
        )
    )
    stop = _stale_clear(FakeUnitOfWork(servers=repo), cp, StopIntentCounter())

    raised: FinalSnapshotRefusedError | None = None
    result: Server | None = None
    with caplog.at_level(logging.WARNING):
        try:
            result = await _enter(entry, stop, community, server_id)
        except FinalSnapshotRefusedError as exc:
            raised = exc

    assert repo.refusal_writes == 1
    stored = repo.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is None
    [failed] = [r for r in caplog.records if _REFUSAL_WRITE_FAILED in r.getMessage()]
    assert failed.levelno == logging.WARNING
    assert failed.exc_info
    assert isinstance(failed.exc_info[1], DatabaseOutageError)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    if entry.startswith("direct"):
        assert raised is None
        assert result is not None
        assert result.assigned_worker_id == WorkerId(worker)
        # The entity reads like the row, which the write did not reach.
        assert result.final_snapshot_refusal is None
    else:
        assert raised is not None
        assert raised.status is code


@pytest.mark.parametrize(
    ("observed", "stop", "dispatched"),
    [
        # The stale-stop arm's own snapshot, then Step C's release.
        (ObservedState.STOPPED, None, ["snapshot"]),
        # A Worker back after a drop: the owed stop, then the release after the
        # final snapshot (``_clear_held_assignment``).
        (
            ObservedState.UNKNOWN,
            CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
            ["stop", "snapshot"],
        ),
    ],
    ids=["stale-stop", "after-a-drop"],
)
async def test_a_retry_that_publishes_releases_the_row_and_clears_the_refusal(
    observed: ObservedState, stop: CommandOutcome | None, dispatched: list[str]
) -> None:
    community, server_id, worker = _ids()
    cp = _ScriptedSnapshots([CommandOutcome(status=CommandStatus.OK)], stop=stop)
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _held(
            community,
            server_id,
            worker,
            refusal=FinalSnapshotRefusal.UNAVAILABLE,
            observed=observed,
        )
    )

    result = await _stale_clear(uow, cp, StopIntentCounter())(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert [kind for kind, _, _ in cp.dispatched] == dispatched
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    assert stored.final_snapshot_refusal is None
    # The returned entity reads like the row the release wrote.
    assert result.assigned_worker_id is None
    assert result.final_snapshot_refusal is None
    assert result.awaiting_hydrate is False


@pytest.mark.parametrize("code", list(_REFUSALS), ids=lambda c: c.value)
async def test_a_late_refused_final_snapshot_holds_the_row(
    code: CommandStatus, caplog: pytest.LogCaptureFixture
) -> None:
    # The late result of an abandoned final snapshot (a dispatch timeout, or a
    # cancelled caller) is a refusal: the row stays held as on an answer in time.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_held(community, server_id, worker, refusal=None))
    unrecorded = UnrecordedStops()

    with caplog.at_level(logging.INFO):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
            unrecorded_stops=unrecorded,
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=_refused(code),
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is _REFUSALS[code]
    assert unrecorded.recorded_at(ServerId(server_id)) == _NOW
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not [r for r in caplog.records if "released worker" in r.getMessage()]


async def test_a_late_refusal_left_unapplied_records_nothing() -> None:
    # Another final snapshot of the server is outstanding, so the late result is
    # dropped, and it marks nothing: the refusal it carries is not the answer the row is
    # waiting on.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_held(community, server_id, worker, refusal=None))

    await StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
        stop_convergence=StopConvergenceGuard(outstanding=lambda _: True),
    ).clear_assignment_after_late_snapshot(
        server_id=ServerId(server_id),
        worker_id=WorkerId(worker),
        outcome=_refused(CommandStatus.BUSY),
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is None


@pytest.mark.parametrize("code", list(_REFUSALS), ids=lambda c: c.value)
async def test_a_held_retry_of_a_late_refusal_leaves_a_released_row_alone(
    code: CommandStatus, caplog: pytest.LogCaptureFixture
) -> None:
    # A held retry takes a row it finds unassigned as released, since its earlier
    # attempt may have made that release. A refusal makes no release, so a retry of one
    # that finds the row released since (by an operator's release without the snapshot,
    # between the attempts) has no hold to keep: it records nothing for the reconciler
    # and logs no hold.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_held(community, server_id, worker, refusal=None))
    uow.servers.by_id[ServerId(server_id)].assigned_worker_id = None
    unrecorded = UnrecordedStops()

    with caplog.at_level(logging.INFO):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
            unrecorded_stops=unrecorded,
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=_refused(code),
            retry=True,
        )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id is None
    assert stored.final_snapshot_refusal is None
    assert unrecorded.recorded_at(ServerId(server_id)) is None
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def _refused_stale_stops(
    stop: StopServer,
    community: uuid.UUID,
    server_id: uuid.UUID,
    *raised: type[BaseException],
) -> None:
    """Run the stale-stop arm once per entry of ``raised``, which it raises."""

    for error in raised:
        with pytest.raises(error):
            await stop.clear_stale_assignment(
                community_id=CommunityId(community),
                server_id=ServerId(server_id),
                worker_connected=True,
            )


@pytest.mark.parametrize("code", list(_REFUSALS), ids=lambda c: c.value)
async def test_a_refusal_whose_commit_answer_was_lost_is_announced_by_the_next_retry(
    code: CommandStatus,
) -> None:
    # The write of the refusal commits, and its answer is lost: the row holds
    # the refusal, and no frame was published. The next refused retry finds it
    # recorded and writes it as a retry, which announces it. The one after that
    # finds it announced and writes nothing.
    community, server_id, worker = _ids()
    repo = RefusalWriteFailsRepository()
    repo.seed(_held(community, server_id, worker, refusal=None))
    uow = CommitAnswerLostUnitOfWork(servers=repo)
    uow.lost_answer = DatabaseOutageError("connection closed mid-operation")
    refusals = UnannouncedRefusals()
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=_ScriptedSnapshots([_refused(code)] * 3),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    await _refused_stale_stops(
        stop, community, server_id, *[FinalSnapshotRefusedError] * 3
    )

    assert repo.refusal_retries == [False, True]
    assert repo.by_id[ServerId(server_id)].final_snapshot_refusal is _REFUSALS[code]
    assert not refusals.pending(ServerId(server_id))


async def test_a_stop_cancelled_at_the_refusal_s_commit_owes_its_frame() -> None:
    # A caller cancelled at the COMMIT's await may leave it landed with no
    # answer read, as a lost one does: the next refused retry announces it.
    community, server_id, worker = _ids()
    repo = RefusalWriteFailsRepository()
    repo.seed(_held(community, server_id, worker, refusal=None))
    uow = CommitAnswerLostUnitOfWork(servers=repo)
    uow.lost_answer = asyncio.CancelledError()
    refusals = UnannouncedRefusals()
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=_ScriptedSnapshots([_refused(CommandStatus.BUSY)] * 2),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    await _refused_stale_stops(
        stop, community, server_id, asyncio.CancelledError, FinalSnapshotRefusedError
    )

    assert repo.refusal_retries == [False, True]
    assert not refusals.pending(ServerId(server_id))


async def test_a_refusal_write_that_fails_before_its_commit_is_not_retried() -> None:
    # A write that fails before its COMMIT is sent changed nothing: the row
    # keeps the refusal it held, announced when it was written. A retry refused
    # the same way again finds it recorded, and writes nothing.
    community, server_id, worker = _ids()
    repo = RefusalWriteFailsRepository(DatabaseOutageError("database unreachable"))
    repo.seed(_held(community, server_id, worker, refusal=FinalSnapshotRefusal.BUSY))
    refusals = UnannouncedRefusals()
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=FakeUnitOfWork(servers=repo),
        control_plane=_ScriptedSnapshots(
            [_refused(CommandStatus.UNAVAILABLE), _refused(CommandStatus.BUSY)]
        ),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    await _refused_stale_stops(
        stop, community, server_id, *[FinalSnapshotRefusedError] * 2
    )

    assert repo.refusal_retries == [False]
    assert not refusals.pending(ServerId(server_id))


@pytest.mark.parametrize("answer", ["timed-out", "session-ended"])
async def test_a_retry_left_unanswered_keeps_the_announcement_owed(
    answer: str,
) -> None:
    # A retry left unanswered keeps the hold, and with it the frame the lost answer
    # still owes: the refused retry after it announces the refusal.
    community, server_id, worker = _ids()
    unanswered = _timed_out(worker) if answer == "timed-out" else _session_ended(worker)
    repo = RefusalWriteFailsRepository()
    repo.seed(_held(community, server_id, worker, refusal=None))
    uow = CommitAnswerLostUnitOfWork(servers=repo)
    uow.lost_answer = DatabaseOutageError("connection closed mid-operation")
    refusals = UnannouncedRefusals()
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=_ScriptedSnapshots(
            [_refused(CommandStatus.BUSY), unanswered, _refused(CommandStatus.BUSY)]
        ),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    await _refused_stale_stops(
        stop,
        community,
        server_id,
        FinalSnapshotRefusedError,
        WorkerUnavailableError,
        FinalSnapshotRefusedError,
    )

    assert repo.refusal_retries == [False, True]
    assert not refusals.pending(ServerId(server_id))


@pytest.mark.parametrize(
    "release",
    [
        # An operator's release without the snapshot.
        "without-snapshot",
        # The stale-stop arm's own snapshot publishes, then Step C's release.
        "stale-stop",
        # A Worker back after a drop: the owed stop, then the release after the
        # final snapshot (``_clear_held_assignment``).
        "after-a-drop",
        # The late result of an abandoned final snapshot publishes.
        "late-result",
    ],
)
async def test_a_release_forgets_the_refusal_owed_its_frame(release: str) -> None:
    # A release publishes its own frame and clears the refusal, so a later
    # hold's refusal is no retry of this one.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _held(
            community,
            server_id,
            worker,
            refusal=FinalSnapshotRefusal.BUSY,
            observed=(
                ObservedState.UNKNOWN
                if release == "after-a-drop"
                else ObservedState.STOPPED
            ),
        )
    )
    refusals = UnannouncedRefusals()
    refusals.record(ServerId(server_id))
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=_ScriptedSnapshots(
            [CommandOutcome(status=CommandStatus.OK)],
            stop=CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
        ),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )
    c, s = CommunityId(community), ServerId(server_id)

    if release == "without-snapshot":
        await ReleaseHeldServer(
            uow=uow,
            stop_convergence=StopConvergenceGuard(),
            unannounced_refusals=refusals,
            store_generation=FakeStoreGenerationReader(),
            bedrock_tunnel_sync=NullBedrockTunnelSync(),
        )(community_id=c, server_id=s)
    elif release == "stale-stop":
        await stop.clear_stale_assignment(
            community_id=c, server_id=s, worker_connected=True
        )
    elif release == "after-a-drop":
        await stop(community_id=c, server_id=s)
    else:
        await stop.clear_assignment_after_late_snapshot(
            server_id=s,
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(status=CommandStatus.OK),
        )

    assert uow.servers.by_id[s].assigned_worker_id is None
    assert not refusals.pending(s)


async def test_a_late_refusal_announces_a_refusal_whose_commit_answer_was_lost() -> (
    None
):
    # The next refused attempt after the lost answer is a late result. Its first
    # attempt writes as a retry, which announces the refusal, and the late
    # refusal after it writes as a first attempt again.
    community, server_id, worker = _ids()
    repo = RefusalWriteFailsRepository()
    repo.seed(_held(community, server_id, worker, refusal=FinalSnapshotRefusal.BUSY))
    refusals = UnannouncedRefusals()
    refusals.record(ServerId(server_id))
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=FakeUnitOfWork(servers=repo),
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    for _ in range(2):
        await stop.clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=_refused(CommandStatus.BUSY),
        )

    assert repo.refusal_retries == [True, False]
    assert not refusals.pending(ServerId(server_id))


async def test_a_late_refusal_whose_commit_answer_was_lost_is_announced_by_the_next_refusal() -> (  # noqa: E501 - the name the issue fixes
    None
):
    # The late write of the refusal commits, and its answer is lost: the row holds the
    # refusal, and no frame was published. The servicer's held retry would announce it,
    # but a session that ends first drops that retry. The next refused attempt, here the
    # stale-stop arm's, announces it.
    community, server_id, worker = _ids()
    s = ServerId(server_id)
    repo = RefusalWriteFailsRepository()
    repo.seed(_held(community, server_id, worker, refusal=None))
    uow = CommitAnswerLostUnitOfWork(servers=repo)
    uow.lost_answer = DatabaseOutageError("connection closed mid-operation")
    refusals = UnannouncedRefusals()
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=_ScriptedSnapshots([_refused(CommandStatus.BUSY)]),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    with pytest.raises(DatabaseOutageError):
        await stop.clear_assignment_after_late_snapshot(
            server_id=s,
            worker_id=WorkerId(worker),
            outcome=_refused(CommandStatus.BUSY),
        )
    assert refusals.pending(s)

    await _refused_stale_stops(stop, community, server_id, FinalSnapshotRefusedError)

    assert repo.refusal_retries == [False, True]
    assert not refusals.pending(s)


@pytest.mark.parametrize("answer", ["in-time", "late"])
async def test_a_refusal_write_whose_exit_raises_after_its_commit_leaves_no_entry(
    answer: str,
) -> None:
    # The write's COMMIT returned, so its frame was published, and then the block's exit
    # raises. The entry is forgotten once the COMMIT returns, so the next refused
    # attempt repeats no frame.
    community, server_id, worker = _ids()
    s = ServerId(server_id)
    repo = RefusalWriteFailsRepository()
    repo.seed(_held(community, server_id, worker, refusal=None))
    refusals = UnannouncedRefusals()
    refusals.record(s)
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=RefusalExitFailsUnitOfWork(servers=repo),
        control_plane=_ScriptedSnapshots([_refused(CommandStatus.BUSY)]),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    if answer == "in-time":
        await _refused_stale_stops(
            stop, community, server_id, FinalSnapshotRefusedError
        )
    else:
        with pytest.raises(DatabaseOutageError):
            await stop.clear_assignment_after_late_snapshot(
                server_id=s,
                worker_id=WorkerId(worker),
                outcome=_refused(CommandStatus.BUSY),
            )

    assert repo.refusal_retries == [True]
    assert not refusals.pending(s)


class _StaleReleaseFailsOnce(RefusalWriteFailsRepository):
    """The stale-stop arm's release fails once, as an outage."""

    def __init__(self) -> None:
        super().__init__()
        self._failed = False

    async def clear_stale_assignment(
        self,
        server_id: ServerId,
        worker_id: WorkerId,
        *,
        observed_at: dt.datetime | None,
        observe_unknown_at: dt.datetime | None = None,
    ) -> bool:
        if not self._failed:
            self._failed = True
            raise DatabaseOutageError("connection closed mid-operation")
        return await super().clear_stale_assignment(
            server_id,
            worker_id,
            observed_at=observed_at,
            observe_unknown_at=observe_unknown_at,
        )


async def test_a_snapshot_whose_release_fails_keeps_the_refusal_owed_its_frame() -> (
    None
):
    # The entry is forgotten once a release lands, not once a snapshot answers: the
    # release's write fails, so the row is still held with the refusal, and its frame is
    # still owed. The refused attempt after it writes the refusal as a retry.
    community, server_id, worker = _ids()
    repo = _StaleReleaseFailsOnce()
    repo.seed(_held(community, server_id, worker, refusal=FinalSnapshotRefusal.BUSY))
    refusals = UnannouncedRefusals()
    refusals.record(ServerId(server_id))
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=FakeUnitOfWork(servers=repo),
        control_plane=_ScriptedSnapshots(
            [CommandOutcome(status=CommandStatus.OK), _refused(CommandStatus.BUSY)],
            stop=CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
        ),
        clock=FakeClock(_NOW),
        unannounced_refusals=refusals,
    )

    await _refused_stale_stops(
        stop, community, server_id, DatabaseOutageError, FinalSnapshotRefusedError
    )

    assert repo.refusal_retries == [True]
    assert not refusals.pending(ServerId(server_id))


async def test_an_owed_refusal_does_not_make_a_late_result_a_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The entry owes a refusal's frame, not a release's: it stays out of the late path's
    # unassigned-row guard and out of its clear's retry. So a late success that finds
    # the row released since, by a release whose commit answer was lost, is no held
    # retry, and announces no release.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(_held(community, server_id, worker, refusal=None))
    uow.servers.by_id[ServerId(server_id)].assigned_worker_id = None
    refusals = UnannouncedRefusals()
    refusals.record(ServerId(server_id))

    with caplog.at_level(logging.INFO):
        await StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=uow,
            control_plane=FakeControlPlane(),
            clock=FakeClock(_NOW),
            unannounced_refusals=refusals,
        ).clear_assignment_after_late_snapshot(
            server_id=ServerId(server_id),
            worker_id=WorkerId(worker),
            outcome=CommandOutcome(status=CommandStatus.OK),
        )

    assert not [r for r in caplog.records if "released worker" in r.getMessage()]


@pytest.mark.parametrize(
    "observed",
    # A drop rewrites the held row to unknown, but a crashed one stays crashed;
    # after an API restart the Worker reads disconnected with the row as it was.
    [ObservedState.UNKNOWN, ObservedState.STOPPED, ObservedState.CRASHED],
    ids=lambda s: s.value,
)
@pytest.mark.parametrize(
    "refusal", list(FinalSnapshotRefusal), ids=lambda refusal: refusal.value
)
async def test_an_operator_stop_of_a_held_row_whose_worker_is_gone_keeps_it(
    observed: ObservedState, refusal: FinalSnapshotRefusal
) -> None:
    # The snapshot the refusal holds the row for is still owed, so a stop while its
    # Worker is gone releases nothing and changes nothing. The row is released by that
    # Worker's return (a retry that settles the snapshot), by the disconnected-Worker
    # leg a full grace after the drop, or by the release without the snapshot.
    community, server_id, worker = _ids()
    cp = FakeControlPlane(connected={WorkerId(worker): False})
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _held(community, server_id, worker, refusal=refusal, observed=observed)
    )
    before = dataclasses.replace(uow.servers.by_id[ServerId(server_id)])

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await _stale_clear(uow, cp, StopIntentCounter())(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert excinfo.value.worker_state is UnavailableWorkerState.NOT_CONNECTED
    assert cp.dispatched == []
    assert uow.servers.by_id[ServerId(server_id)] == before


async def test_a_held_row_whose_retry_meets_a_drop_stays_held_against_a_stop() -> None:
    # An operator retries a held row's snapshot, and the Worker drops while the retry is
    # in flight. The retry keeps the refusal, so the stop sent while the Worker is gone
    # keeps the row too.
    community, server_id, worker = _ids()
    cp = _ScriptedSnapshots([_session_ended(worker)])
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _held(community, server_id, worker, refusal=FinalSnapshotRefusal.UNAVAILABLE)
    )
    stop = _stale_clear(uow, cp, StopIntentCounter())
    with pytest.raises(WorkerUnavailableError):
        await stop(community_id=CommunityId(community), server_id=ServerId(server_id))
    cp.end_session(WorkerId(worker), at=_NOW)
    await uow.servers.mark_worker_servers_unknown(WorkerId(worker), _NOW)

    with pytest.raises(WorkerUnavailableError) as excinfo:
        await stop(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert excinfo.value.worker_state is UnavailableWorkerState.NOT_CONNECTED
    assert [kind for kind, _, _ in cp.dispatched] == ["snapshot"]
    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.observed_state is ObservedState.UNKNOWN
    assert stored.assigned_worker_id == WorkerId(worker)
    assert stored.final_snapshot_refusal is FinalSnapshotRefusal.UNAVAILABLE


class _HeldFailureWrites(FakeServerRepository):
    """Counts the writes of a held stop's failure that land: the real adapter stages one
    status frame for each."""

    def __init__(self) -> None:
        super().__init__()
        self.held_failure_writes = 0

    async def record_held_final_snapshot_failure(
        self, server_id: ServerId, failure: FinalSnapshotFailure
    ) -> bool:
        written = await super().record_held_final_snapshot_failure(server_id, failure)
        self.held_failure_writes += written
        return written


class _HoldOverReconnects:
    """A stop whose final snapshot meets ``answers``, each retried after a reconnect.

    The operator's stop is answered OK and its final snapshot meets the first
    answer. Each :meth:`retry` is the route the reconciler takes once the Worker
    drops and comes back: the drop marks the held row ``unknown``, so the retry
    re-sends the stop, the Worker answers ``SERVER_NOT_FOUND``, and its release
    takes the final snapshot again.
    """

    def __init__(
        self,
        ids: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
        answers: list[CommandOutcome | Exception],
    ) -> None:
        self.community, server_id, worker = ids
        self.server_id, self.worker = ServerId(server_id), WorkerId(worker)
        self.repo = _HeldFailureWrites()
        self.uow = FakeUnitOfWork(servers=self.repo)
        self.uow.servers.seed(
            _server(
                community_id=self.community,
                server_id=server_id,
                desired=DesiredState.RUNNING,
                observed=ObservedState.RUNNING,
                worker_id=worker,
            )
        )
        self.clock = FakeClock(_NOW)
        self.cp = _ScriptedSnapshots(
            answers, stop=CommandOutcome(status=CommandStatus.OK)
        )
        self.stop = StopServer(
            store_generation=FakeStoreGenerationReader(),
            uow=self.uow,
            control_plane=self.cp,
            clock=self.clock,
        )

    @property
    def row(self) -> Server:
        return self.uow.servers.by_id[self.server_id]

    async def stop_it(self) -> None:
        await self.stop(
            community_id=CommunityId(self.community), server_id=self.server_id
        )
        self.cp._outcomes["stop"] = CommandOutcome(
            status=CommandStatus.SERVER_NOT_FOUND
        )

    async def retry(self) -> Server | None:
        """Drop the Worker, bring it back, and re-send the stop; ``None`` if held."""

        self.clock.set(self.clock.now() + dt.timedelta(seconds=1))
        self.cp.end_session(self.worker, at=self.clock.now())
        await self.uow.servers.mark_worker_servers_unknown(
            self.worker, self.clock.now()
        )
        self.cp._connected[self.worker] = True
        del self.cp.offline_since[self.worker]
        self.clock.set(self.clock.now() + dt.timedelta(seconds=1))
        with suppress(WorkerUnavailableError, FinalSnapshotRefusedError):
            return await self.stop.redispatch_stop(
                community_id=CommunityId(self.community), server_id=self.server_id
            )
        return None


async def test_a_hold_whose_final_snapshot_keeps_meeting_a_session_end_says_so() -> (
    None
):
    # The row stays held with no bound, so the third session end in a row records it on
    # the row, once, for the operator.
    ids = _ids()
    hold = _HoldOverReconnects(ids, [_session_ended(ids[2]) for _ in range(4)])
    await hold.stop_it()
    await hold.retry()
    assert hold.row.final_snapshot_failure is None

    await hold.retry()
    await hold.retry()

    assert hold.row.assigned_worker_id == hold.worker
    assert hold.row.final_snapshot_failure == FinalSnapshotFailure(
        reason="session_ended", worker_id=hold.worker
    )
    assert hold.repo.held_failure_writes == 1
    assert [kind for kind, _, _ in hold.cp.dispatched] == ["stop", "snapshot"] * 4


@pytest.mark.parametrize("between", ["timed-out", "refused"])
async def test_another_final_snapshot_outcome_restarts_the_session_end_count(
    between: str,
) -> None:
    ids = _ids()
    other = (
        _timed_out(ids[2]) if between == "timed-out" else _refused(CommandStatus.BUSY)
    )
    ended = [_session_ended(ids[2]) for _ in range(4)]
    hold = _HoldOverReconnects(ids, [ended[0], other, *ended[1:]])
    await hold.stop_it()
    for _ in range(3):
        await hold.retry()
    assert hold.row.final_snapshot_failure is None

    await hold.retry()

    assert hold.row.final_snapshot_failure == FinalSnapshotFailure(
        reason="session_ended", worker_id=hold.worker
    )


@pytest.mark.parametrize("end", ["published", "working-set-absent", "released"])
async def test_the_session_end_notice_ends_with_the_hold(end: str) -> None:
    # The notice describes a held row, so the release ends it. A snapshot that publishes
    # clears it, and so does one that finds nothing to capture, and the operator's
    # release of a row a refusal then held.
    answer = {
        "published": CommandOutcome(status=CommandStatus.OK),
        "working-set-absent": CommandOutcome(
            status=CommandStatus.SERVER_NOT_FOUND, message=_WORKING_SET_ABSENT_MESSAGE
        ),
        "released": _refused(CommandStatus.BUSY),
    }[end]
    ids = _ids()
    hold = _HoldOverReconnects(
        ids, [*(_session_ended(ids[2]) for _ in range(3)), answer]
    )
    await hold.stop_it()
    await hold.retry()
    await hold.retry()
    assert hold.row.final_snapshot_failure is not None

    released = await hold.retry()
    if end == "released":
        assert hold.row.assigned_worker_id == hold.worker
        released = await ReleaseHeldServer(
            uow=hold.uow,
            stop_convergence=StopConvergenceGuard(),
            unannounced_refusals=UnannouncedRefusals(),
            store_generation=FakeStoreGenerationReader(),
            bedrock_tunnel_sync=NullBedrockTunnelSync(),
        )(community_id=CommunityId(hold.community), server_id=hold.server_id)

    assert released is not None
    assert hold.row.assigned_worker_id is None
    assert hold.row.final_snapshot_failure is None
    assert released.final_snapshot_failure is None


async def test_start_invalid_state_syncs_bedrock_tunnel_open() -> None:
    # INVALID_STATE convergence on __call__ must invoke the Bedrock tunnel sync with
    # running=True when the server carries a bedrock_port.
    community, server_id, worker = _ids()
    bedrock_port = 19132
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            bedrock_port=bedrock_port,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=CommandStatus.INVALID_STATE, message="already running"
            )
        },
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert len(tunnel_sync.calls) == 1
    sid, wid, port, running = tunnel_sync.calls[0]
    assert sid == ServerId(server_id)
    assert wid == WorkerId(worker)
    assert port == bedrock_port
    assert running is True


async def test_start_invalid_state_no_sync_when_write_dropped() -> None:
    # When the freshness guard drops the observed=running write (applied=False), the
    # tunnel sync must NOT be called.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    seeded = _server(
        community_id=community,
        server_id=server_id,
        bedrock_port=19132,
    )
    # A fresher write already stamped the row; the guard drops the equal-stamped write.
    seeded.observed_at = _NOW
    uow.servers.seed(seeded)
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=CommandStatus.INVALID_STATE, message="already running"
            )
        },
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    assert tunnel_sync.calls == []


async def test_start_busy_does_not_sync_bedrock_tunnel() -> None:
    # BUSY is NOT positive evidence — no tunnel sync.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            bedrock_port=19132,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(status=CommandStatus.BUSY, message="in flight")
        },
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    with pytest.raises(CommandDispatchError):
        await use_case(
            community_id=CommunityId(community), server_id=ServerId(server_id)
        )

    assert tunnel_sync.calls == []


async def test_redispatch_start_invalid_state_syncs_bedrock_tunnel_open() -> None:
    community, server_id, worker = _ids()
    bedrock_port = 19132
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.UNKNOWN,
            worker_id=worker,
            bedrock_port=bedrock_port,
        )
    )
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.INVALID_STATE, message="running")
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case.redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert len(tunnel_sync.calls) == 1
    sid, wid, port, running = tunnel_sync.calls[0]
    assert sid == ServerId(server_id)
    assert wid == WorkerId(worker)
    assert port == bedrock_port
    assert running is True


async def test_redispatch_start_invalid_state_no_sync_when_write_dropped() -> None:
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    seeded = _server(
        community_id=community,
        server_id=server_id,
        desired=DesiredState.RUNNING,
        observed=ObservedState.UNKNOWN,
        worker_id=worker,
        bedrock_port=19132,
    )
    seeded.observed_at = _NOW
    uow.servers.seed(seeded)
    cp = FakeControlPlane(
        outcome=CommandOutcome(status=CommandStatus.INVALID_STATE, message="running")
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case.redispatch_start(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    assert tunnel_sync.calls == []


async def test_stop_server_not_found_syncs_bedrock_tunnel_close() -> None:
    community, server_id, worker = _ids()
    bedrock_port = 19132
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
            bedrock_port=bedrock_port,
        )
    )
    cp = FakeControlPlane(outcome=CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND))
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    # Closed with the stop's write, and again with its release.
    assert (
        tunnel_sync.calls
        == [(ServerId(server_id), WorkerId(worker), bedrock_port, False)] * 2
    )


async def test_stop_confirmed_syncs_bedrock_tunnel_close() -> None:
    community, server_id, worker = _ids()
    bedrock_port = 19132
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.RUNNING,
            observed=ObservedState.RUNNING,
            worker_id=worker,
            bedrock_port=bedrock_port,
        )
    )
    cp = FakeControlPlane()
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    # Closed with the stop's write, and again with its release.
    assert (
        tunnel_sync.calls
        == [(ServerId(server_id), WorkerId(worker), bedrock_port, False)] * 2
    )


async def test_redispatch_stop_server_not_found_syncs_bedrock_tunnel_close() -> None:
    community, server_id, worker = _ids()
    bedrock_port = 19132
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
            bedrock_port=bedrock_port,
        )
    )
    cp = FakeControlPlane(outcome=CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND))
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case.redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    # Closed with the stop's write, and again with its release.
    assert [call[2:] for call in tunnel_sync.calls] == [(bedrock_port, False)] * 2


async def test_redispatch_stop_confirmed_syncs_bedrock_tunnel_close() -> None:
    community, server_id, worker = _ids()
    bedrock_port = 19132
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=DesiredState.STOPPED,
            observed=ObservedState.RUNNING,
            worker_id=worker,
            bedrock_port=bedrock_port,
        )
    )
    cp = FakeControlPlane()
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case.redispatch_stop(
        community_id=CommunityId(community), server_id=ServerId(server_id)
    )

    # Closed with the stop's write, and again with its release.
    assert [call[2:] for call in tunnel_sync.calls] == [(bedrock_port, False)] * 2


async def test_start_invalid_state_no_sync_without_bedrock_port() -> None:
    # A server without a bedrock_port passes bedrock_port=None through, and the Port
    # decides whether to act on it.
    community, server_id, worker = _ids()
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(community_id=community, server_id=server_id)  # no bedrock_port
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={
            "start": CommandOutcome(
                status=CommandStatus.INVALID_STATE, message="already running"
            )
        },
    )
    tunnel_sync = FakeBedrockTunnelSync()
    use_case = StartServer(
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
        jar_provisioner=FakeJarProvisioner(),
        store_generation=FakeStoreGenerationReader(),
        file_store=FakeFileStore(seed_eula=True),
        bedrock_tunnel_sync=tunnel_sync,
    )

    await use_case(community_id=CommunityId(community), server_id=ServerId(server_id))

    # The real BedrockTunnelSyncer returns early on bedrock_port=None.
    assert len(tunnel_sync.calls) == 1
    assert tunnel_sync.calls[0][2] is None  # bedrock_port


# A write that converges observed state from the Worker's answer is stamped
# with the instant the API read that answer, which the outcome carries, and not
# when the write is made. Each answer here was read a second before the clock
# reads, so a write stamped as it is made would read ``_NOW``.

_ANSWERED_AT = _NOW - dt.timedelta(seconds=1)

# Each call site of a convergence, by the one path that reaches it: the row it
# starts from (desired, observed, assigned), the command the Worker answers, its
# answer, and the observed state written from it.
_CONVERGENCES = {
    # StartServer.__call__: the start, or the hydrate before it, is refused
    # because an instance already runs.
    "start": (
        DesiredState.STOPPED,
        ObservedState.STOPPED,
        False,
        "start",
        CommandStatus.INVALID_STATE,
        ObservedState.RUNNING,
    ),
    "start-hydrate": (
        DesiredState.STOPPED,
        ObservedState.STOPPED,
        False,
        "hydrate",
        CommandStatus.INVALID_STATE,
        ObservedState.RUNNING,
    ),
    # The reconciler's placement of a running intent no Worker holds.
    "placement-hydrate": (
        DesiredState.RUNNING,
        ObservedState.UNKNOWN,
        False,
        "hydrate",
        CommandStatus.INVALID_STATE,
        ObservedState.RUNNING,
    ),
    # The reconciler's re-sent start.
    "redispatch-start": (
        DesiredState.RUNNING,
        ObservedState.CRASHED,
        True,
        "start",
        CommandStatus.INVALID_STATE,
        ObservedState.RUNNING,
    ),
    # StopServer.__call__, confirmed or answered that no instance remains.
    "stop-confirmed": (
        DesiredState.RUNNING,
        ObservedState.RUNNING,
        True,
        "stop",
        CommandStatus.OK,
        ObservedState.STOPPED,
    ),
    "stop-not-found": (
        DesiredState.RUNNING,
        ObservedState.RUNNING,
        True,
        "stop",
        CommandStatus.SERVER_NOT_FOUND,
        ObservedState.STOPPED,
    ),
    # The reconciler's re-sent stop, which an operator's stop of a row already
    # stopped also runs.
    "redispatch-stop-confirmed": (
        DesiredState.STOPPED,
        ObservedState.RUNNING,
        True,
        "stop",
        CommandStatus.OK,
        ObservedState.STOPPED,
    ),
    "redispatch-stop-not-found": (
        DesiredState.STOPPED,
        ObservedState.RUNNING,
        True,
        "stop",
        CommandStatus.SERVER_NOT_FOUND,
        ObservedState.STOPPED,
    ),
}


async def _converge(
    entry: str,
    uow: FakeUnitOfWork,
    cp: FakeControlPlane,
    community: uuid.UUID,
    server_id: uuid.UUID,
) -> None:
    c, s = CommunityId(community), ServerId(server_id)
    stop = StopServer(
        store_generation=FakeStoreGenerationReader(),
        uow=uow,
        control_plane=cp,
        clock=FakeClock(_NOW),
    )
    start = _start_server(uow, cp)
    if entry.startswith("redispatch-stop"):
        await stop.redispatch_stop(community_id=c, server_id=s)
    elif entry.startswith("stop"):
        await stop(community_id=c, server_id=s)
    elif entry == "redispatch-start":
        await start.redispatch_start(community_id=c, server_id=s)
    elif entry == "placement-hydrate":
        await start.place_and_start(community_id=c, server_id=s)
    elif entry == "start-hydrate":
        with pytest.raises(InvalidLifecycleTransitionError):
            await start(community_id=c, server_id=s)
    else:
        await start(community_id=c, server_id=s)


@pytest.mark.parametrize("entry", list(_CONVERGENCES))
async def test_a_convergence_is_stamped_when_its_answer_was_read(entry: str) -> None:
    community, server_id, worker = _ids()
    desired, observed, assigned, kind, status, converged = _CONVERGENCES[entry]
    uow = FakeUnitOfWork()
    uow.servers.seed(
        _server(
            community_id=community,
            server_id=server_id,
            desired=desired,
            observed=observed,
            worker_id=worker if assigned else None,
        )
    )
    cp = FakeControlPlane(
        place_to=WorkerId(worker),
        outcomes={kind: CommandOutcome(status=status, answered_at=_ANSWERED_AT)},
    )

    await _converge(entry, uow, cp, community, server_id)

    stored = uow.servers.by_id[ServerId(server_id)]
    assert (stored.observed_state, stored.observed_at) == (converged, _ANSWERED_AT)
