"""Integration tests for the Bedrock relay tunnel lifecycle dispatch.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5). Drives the real
:class:`ServersServerStateSink` (the control-plane event path's write-back,
CONTROL_PLANE.md Section 4.3) against a real server + plugin row, with a real
:class:`GrpcControlPlane` over a fake worker outbound queue standing in for the
Worker's control-plane stream -- the same "fake worker stream" pattern
``tests/fleet/test_relay_service.py`` uses for ``TunnelDial`` dispatch.

The tests cover:

- a running Bedrock-enabled server dispatches ``OpenBedrockTunnel`` with a
  valid token + port;
- a stopped one dispatches ``CloseBedrockTunnel``, and the token used to open
  it no longer validates;
- a stop that releases the server from a disconnected Worker leaves its token
  invalid too;
- so does a release without the final snapshot, also when the database fails
  just after its COMMIT or the COMMIT's answer is lost;
- a non-Bedrock server, and a Bedrock-enabled server whose only Geyser copy is disabled,
  dispatch neither.

The relay's ``Register`` is a driver too: after an API restart,
whichever of the relay's registration and the Worker's resync comes first, the
running tunnel gets one open carrying a token the new process knows.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from typing import Any

import grpc
import pytest
from sqlalchemy import event as sa_event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import Community
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as CommunityCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import CommunityName
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.fleet.adapters import relay_server
from mc_server_dashboard_api.fleet.adapters.control_plane import (
    ControlPlaneState,
    GrpcControlPlane,
)
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.adapters.relay_server import RelayServicer
from mc_server_dashboard_api.fleet.adapters.relay_state import (
    BedrockTunnelTable,
    JoinTokenTable,
    RelayRegistration,
)
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId as FleetWorkerId
from mc_server_dashboard_api.servers.adapters.bedrock_tunnel_sync import (
    BedrockTunnelSyncer,
)
from mc_server_dashboard_api.servers.adapters.repositories import (
    SqlAlchemyServerRepository,
)
from mc_server_dashboard_api.servers.adapters.server_route_resolver import (
    ServersServerRouteResolver,
)
from mc_server_dashboard_api.servers.adapters.server_state_sink import (
    ServersServerStateSink,
)
from mc_server_dashboard_api.servers.adapters.session_sink import ServersSessionSink
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.lifecycle import StopServer
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.application.release_held_server import (
    ReleaseHeldServer,
)
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.unannounced_refusals import (
    UnannouncedRefusals,
)
from mc_server_dashboard_api.servers.domain.clock import Clock
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
    WorkerUnavailableError,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import CommandDispatchError
from mc_server_dashboard_api.servers.domain.plugin import (
    LoaderType,
    PluginId,
    PluginSide,
    PluginSource,
    ServerPlugin,
)
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    ObservedState,
    ServerId,
    WorkerId,
)
from mcsd.relay.v1 import relay_pb2 as relay_pb
from tests.fleet.fakes import FakeClock as FleetFakeClock
from tests.integration.test_held_report_frame import _first_commit_answer_lost
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeFileStore,
    FakeStoreGenerationReader,
    FakeVersionValidator,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 7, 2, 12, 0, tzinfo=dt.timezone.utc)
_RELAY_ENDPOINT = "relay.example.com:25665"
_RELAY_CA_PEM = "CA-PEM"
_BEDROCK_TUNNEL_PORT = 25675
_BEDROCK_PORT = 19132
_RELAY_CREDENTIAL = "shared-relay-secret"


class _AdvancingClock(Clock):
    """A clock that advances one second on every ``now()`` call.

    ``record_observed_state``'s monotonic write guard drops a same-instant duplicate; a
    test that calls it twice in a row (running, then stopped) needs each write stamped
    strictly later than the last.
    """

    def __init__(self, start: dt.datetime) -> None:
        self._next = start

    def now(self) -> dt.datetime:
        current = self._next
        self._next = current + dt.timedelta(seconds=1)
        return current

    def monotonic(self) -> float:
        return 0.0


async def _seed_community(engine: AsyncEngine) -> uuid.UUID:
    community = Community(
        id=CommunityCommunityId(uuid.uuid4()),
        name=CommunityName(f"guild-{uuid.uuid4()}"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    factory = create_session_factory(engine)
    async with CommunityUnitOfWork(factory) as uow:
        await uow.communities.add(community)
        await uow.commit()
    return community.id.value


async def _create_running_server(
    engine: AsyncEngine, *, bedrock_port: int | None, worker_id: uuid.UUID
) -> ServerId:
    """Create a server, assign it to ``worker_id``, and mark it desired=running.

    ``update`` persists the (possibly ``None``) Bedrock port; ``update_lifecycle`` then
    assigns the Worker, which ``record_observed_state``'s ownership guard requires to
    match the reporting one.
    """

    community_id = await _seed_community(engine)
    factory = create_session_factory(engine)
    server = await CreateServer(
        uow=ServersUnitOfWork(factory, InProcessRealTimeEvents()),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=PortRange(start=25565, end=25664),
    )(
        community_id=CommunityId(community_id),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="paper",
        config={},
    )
    async with ServersUnitOfWork(factory, InProcessRealTimeEvents()) as uow:
        loaded = await uow.servers.get_by_id(server.id)
        assert loaded is not None
        loaded.bedrock_port = bedrock_port
        await uow.servers.update(loaded)
        loaded.desired_state = DesiredState.RUNNING
        loaded.assigned_worker_id = WorkerId(worker_id)
        loaded.updated_at = _NOW
        applied = await uow.servers.update_lifecycle(
            loaded, expected_from=DesiredState.STOPPED, expected_assigned_worker_id=None
        )
        assert applied is True
        await uow.commit()
    return server.id


def _geyser_plugin(
    server_id: ServerId, *, enabled: bool = True, side: PluginSide = "server"
) -> ServerPlugin:
    clean_path = "plugins/Geyser-Spigot.jar"
    return ServerPlugin(
        id=PluginId.new(),
        server_id=server_id,
        rel_path=clean_path if enabled else f"{clean_path}.disabled",
        filename="Geyser-Spigot.jar",
        display_name="Geyser-Spigot",
        description=None,
        loader_type=LoaderType.PLUGIN,
        source=PluginSource.MODRINTH,
        source_project_id="wKkoqHrH",
        source_version_id="v1",
        version_number="2.0.0",
        checksum_sha512="abc",
        sha256=None,
        size_bytes=100,
        enabled=enabled,
        side=side,
        installed_by=None,
        created_at=_NOW,
        updated_at=_NOW,
        mod_identifier="geyser-spigot",
    )


async def _add_plugin(engine: AsyncEngine, plugin: ServerPlugin) -> None:
    factory = create_session_factory(engine)
    async with ServersUnitOfWork(factory) as uow:
        await uow.plugins.add(plugin)
        await uow.commit()


class _RelayContext:
    """A servicer context presenting the relay credential."""

    def invocation_metadata(self) -> list[tuple[str, str]]:
        return [("authorization", f"Bearer {_RELAY_CREDENTIAL}")]

    async def abort(self, code: grpc.StatusCode, details: str = "") -> None:
        raise AssertionError(f"Register aborted: {code} {details}")


class _Harness:
    """One API process over a fake worker outbound queue.

    A real GrpcControlPlane, and the process's in-memory relay state: the relay
    registration, the Bedrock token table, the syncer, the sink and the
    RelayService servicer, wired as ``app.py`` wires them.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        worker_id: uuid.UUID,
        registered: bool = True,
        stream: _Harness | None = None,
        start: dt.datetime = _NOW,
        bedrock_enabled: bool = True,
    ) -> None:
        self.engine = engine
        self.worker_id = worker_id
        if stream is None:
            control_plane_state = ControlPlaneState()
            self.queue = control_plane_state.open_session(
                FleetWorkerId(str(worker_id)), session=0
            )
            self.control_plane = GrpcControlPlane(
                control_plane_state,
                clock=FleetFakeClock(_NOW),
                timeout_seconds=5.0,
            )
        else:
            self.queue = stream.queue
            self.control_plane = stream.control_plane
        factory = create_session_factory(engine)
        self.registration = RelayRegistration()
        if registered:
            self.registration.set(endpoint=_RELAY_ENDPOINT, ca_pem=_RELAY_CA_PEM)
        self.bedrock_tunnel_table = BedrockTunnelTable()
        self.clock = _AdvancingClock(start)
        self.syncer = BedrockTunnelSyncer(
            factory,
            control_plane=self.control_plane,
            relay_registration=self.registration,
            bedrock_tunnel_table=self.bedrock_tunnel_table,
            bedrock_tunnel_port=_BEDROCK_TUNNEL_PORT,
            bedrock_enabled=bedrock_enabled,
        )
        self.sink = ServersServerStateSink(
            factory,
            clock=self.clock,
            real_time_events=InProcessRealTimeEvents(),
            bedrock_tunnel_syncer=self.syncer,
        )
        self.servicer = RelayServicer(
            credential=_RELAY_CREDENTIAL,
            base_domain="mc.example.com",
            registration=self.registration,
            token_table=JoinTokenTable(),
            bedrock_tunnel_table=self.bedrock_tunnel_table,
            resolver=ServersServerRouteResolver(factory),
            registry=InMemoryWorkerRegistry(
                clock=FleetFakeClock(_NOW), heartbeat_timeout=dt.timedelta(seconds=30)
            ),
            control_plane=self.control_plane,
            session_sink=ServersSessionSink(factory),
            clock=FleetFakeClock(_NOW),
            bedrock_tunnel_reopener=self.syncer,
        )

    async def restart(self) -> _Harness:
        """The process after an API restart: the same Worker stream and database, but no
        relay registered and no token known. The Worker's servers are left ``unknown``,
        as the old process leaves them when the Worker's session ends, until its resync
        reports them again. The new clock starts later, so its writes are fresher (the
        monotonic guard)."""

        await self.sink.mark_worker_servers_unknown(worker_id=str(self.worker_id))
        return _Harness(
            self.engine,
            worker_id=self.worker_id,
            registered=False,
            stream=self,
            start=_NOW + dt.timedelta(minutes=1),
        )

    async def record(self, *, server_id: ServerId, state: str) -> None:
        await self.sink.record_observed_state(
            server_id=str(server_id.value),
            worker_id=str(self.worker_id),
            state=state,
            observed_at=self.clock.now(),
        )

    async def relay_registers(self) -> None:
        await self.servicer.Register(
            relay_pb.RegisterRequest(
                tunnel_endpoint=_RELAY_ENDPOINT, tunnel_ca_pem=_RELAY_CA_PEM
            ),
            _RelayContext(),
        )

    def queue_empty(self) -> bool:
        return self.queue.empty()


async def test_running_bedrock_server_dispatches_open_with_valid_token_and_port(
    engine: AsyncEngine,
) -> None:
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)

    await harness.record(server_id=server_id, state="running")

    message = await harness.queue.get()
    assert message.api_command.server_id == str(server_id.value)
    open_cmd = message.api_command.open_bedrock_tunnel
    assert open_cmd.server_id == str(server_id.value)
    assert open_cmd.bedrock_port == _BEDROCK_PORT
    assert open_cmd.relay_endpoint == f"relay.example.com:{_BEDROCK_TUNNEL_PORT}"
    assert open_cmd.tls_ca_pem == _RELAY_CA_PEM
    assert len(open_cmd.token) == 32
    assert harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value),
        bedrock_port=_BEDROCK_PORT,
        token=open_cmd.token,
    )


async def test_stopped_bedrock_server_dispatches_close_and_invalidates_token(
    engine: AsyncEngine,
) -> None:
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)

    await harness.record(server_id=server_id, state="running")
    open_message = await harness.queue.get()
    token = open_message.api_command.open_bedrock_tunnel.token

    await harness.record(server_id=server_id, state="stopped")

    close_message = await harness.queue.get()
    assert close_message.api_command.server_id == str(server_id.value)
    assert close_message.api_command.WhichOneof("command") == "close_bedrock_tunnel"
    assert close_message.api_command.close_bedrock_tunnel.server_id == str(
        server_id.value
    )
    # The token minted at open no longer validates once the tunnel is closed.
    assert not harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=token
    )


async def test_stop_releasing_from_a_disconnected_worker_invalidates_token(
    engine: AsyncEngine,
) -> None:
    # The Worker's session ends with the server running, so no report of the
    # process gone ever closes the tunnel. The operator's stop cannot reach the
    # Worker, and the second stop releases the server without it.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    await harness.record(server_id=server_id, state="running")
    token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token
    await harness.sink.mark_worker_servers_unknown(worker_id=str(worker_id))
    assert harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=token
    )
    factory = create_session_factory(engine)
    async with ServersUnitOfWork(factory) as uow:
        row = await uow.servers.get_by_id(server_id)
    assert row is not None
    stop = StopServer(
        uow=ServersUnitOfWork(factory, InProcessRealTimeEvents()),
        control_plane=FakeControlPlane(
            connected={WorkerId(worker_id): False}, raise_unavailable=True
        ),
        clock=harness.clock,
        store_generation=FakeStoreGenerationReader(),
        bedrock_tunnel_sync=harness.syncer,
    )

    with pytest.raises(WorkerUnavailableError):
        await stop(community_id=row.community_id, server_id=server_id)
    released = await stop(community_id=row.community_id, server_id=server_id)

    assert released.assigned_worker_id is None
    assert not harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=token
    )


class _HeldServer:
    """A Geyser server held by a refused stop, whose open tunnel has ``token``."""

    def __init__(
        self,
        harness: _Harness,
        row: Server,
        token: str,
        stop_convergence: StopConvergenceGuard,
        unannounced_refusals: UnannouncedRefusals,
    ) -> None:
        self.harness = harness
        self.row = row
        self.token = token
        self._stop_convergence = stop_convergence
        self._unannounced_refusals = unannounced_refusals

    async def release(self, engine: AsyncEngine) -> Server:
        """Release it without its final snapshot, through ``engine``."""

        return await ReleaseHeldServer(
            uow=ServersUnitOfWork(
                create_session_factory(engine), InProcessRealTimeEvents()
            ),
            stop_convergence=self._stop_convergence,
            unannounced_refusals=self._unannounced_refusals,
            store_generation=FakeStoreGenerationReader(),
            bedrock_tunnel_sync=self.harness.syncer,
        )(community_id=self.row.community_id, server_id=self.row.id)

    def token_valid(self) -> bool:
        return self.harness.bedrock_tunnel_table.validate(
            server_id=str(self.row.id.value),
            bedrock_port=_BEDROCK_PORT,
            token=self.token,
        )


async def _held_server(engine: AsyncEngine) -> _HeldServer:
    # The Worker's session ends while the server runs. Once back, it refuses the
    # stop over a leftover container, so the server stays held until an operator
    # releases it without its final snapshot.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    await harness.record(server_id=server_id, state="running")
    token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token
    await harness.sink.mark_worker_servers_unknown(worker_id=str(worker_id))
    factory = create_session_factory(engine)
    async with ServersUnitOfWork(factory) as uow:
        row = await uow.servers.get_by_id(server_id)
    assert row is not None
    stop_convergence = StopConvergenceGuard()
    unannounced_refusals = UnannouncedRefusals()
    stop = StopServer(
        uow=ServersUnitOfWork(factory, InProcessRealTimeEvents()),
        control_plane=FakeControlPlane(
            outcomes={
                "stop": CommandOutcome(
                    status=CommandStatus.UNAVAILABLE, message="leftover"
                )
            }
        ),
        clock=harness.clock,
        store_generation=FakeStoreGenerationReader(),
        bedrock_tunnel_sync=harness.syncer,
        stop_convergence=stop_convergence,
        unannounced_refusals=unannounced_refusals,
    )
    with pytest.raises(CommandDispatchError):
        await stop(community_id=row.community_id, server_id=server_id)
    return _HeldServer(harness, row, token, stop_convergence, unannounced_refusals)


async def test_releasing_a_held_server_invalidates_token(engine: AsyncEngine) -> None:
    held = await _held_server(engine)

    released = await held.release(engine)

    assert released.assigned_worker_id is None
    assert not held.token_valid()


async def test_releasing_a_held_server_closes_its_tunnel_when_the_database_then_fails(
    engine: AsyncEngine,
) -> None:
    # Every statement after the release's COMMIT fails, so nothing can read
    # whether the server loads a Geyser once the release has landed.
    held = await _held_server(engine)
    down = False

    def _fail_after_this_commit(_conn: object) -> None:
        nonlocal down
        down = True

    def _refuse_when_down(*_args: object) -> None:
        if down:
            raise OSError("the database is down")

    sa_event.listen(engine.sync_engine, "commit", _fail_after_this_commit)
    sa_event.listen(engine.sync_engine, "before_cursor_execute", _refuse_when_down)
    try:
        released = await held.release(engine)
    finally:
        sa_event.remove(engine.sync_engine, "commit", _fail_after_this_commit)
        sa_event.remove(engine.sync_engine, "before_cursor_execute", _refuse_when_down)

    assert released.assigned_worker_id is None
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        row = await uow.servers.get_by_id(held.row.id)
    assert row is not None
    assert row.assigned_worker_id is None
    assert not held.token_valid()
    command = held.harness.queue.get_nowait().api_command
    assert command.WhichOneof("command") == "close_bedrock_tunnel"


async def test_releasing_a_held_server_closes_its_tunnel_when_the_commit_answer_is_lost(
    engine: AsyncEngine,
) -> None:
    # The release's COMMIT lands, but its answer is lost with its connection: the
    # release raises, and a retry finds the server released and refuses it.
    held = await _held_server(engine)

    async with _first_commit_answer_lost() as (_proxy, proxied):
        with pytest.raises(DBAPIError):
            await held.release(proxied)

    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        row = await uow.servers.get_by_id(held.row.id)
    assert row is not None
    assert row.assigned_worker_id is None
    assert not held.token_valid()
    command = held.harness.queue.get_nowait().api_command
    assert command.WhichOneof("command") == "close_bedrock_tunnel"


async def test_a_confirmed_stop_whose_stopped_write_lost_invalidates_token(
    engine: AsyncEngine,
) -> None:
    # The Worker's session ends and comes back between its answer to the stop and
    # the final snapshot, and its stopped report is lost. The unknown written at the
    # session's end is stamped later than the stop's own stopped, which then does not
    # land, so only the release after the final snapshot can close the tunnel.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    await harness.record(server_id=server_id, state="running")
    token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token
    factory = create_session_factory(engine)
    async with ServersUnitOfWork(factory) as uow:
        row = await uow.servers.get_by_id(server_id)
    assert row is not None

    class _SessionEndsAfterTheStop(FakeControlPlane):
        async def stop(self, **kwargs: Any) -> CommandOutcome:
            await super().stop(**kwargs)
            answered_at = harness.clock.now()
            await harness.sink.mark_worker_servers_unknown(
                worker_id=str(worker_id),
                observed_at=answered_at + dt.timedelta(seconds=1),
            )
            return CommandOutcome(status=CommandStatus.OK, answered_at=answered_at)

    stop = StopServer(
        uow=ServersUnitOfWork(factory, InProcessRealTimeEvents()),
        control_plane=_SessionEndsAfterTheStop(),
        clock=harness.clock,
        store_generation=FakeStoreGenerationReader(),
        bedrock_tunnel_sync=harness.syncer,
    )

    await stop(community_id=row.community_id, server_id=server_id)

    async with ServersUnitOfWork(factory) as uow:
        released = await uow.servers.get_by_id(server_id)
    assert released is not None
    assert released.assigned_worker_id is None
    assert released.observed_state is ObservedState.UNKNOWN
    assert not harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=token
    )


async def test_non_bedrock_server_dispatches_neither(engine: AsyncEngine) -> None:
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=None, worker_id=worker_id
    )
    harness = _Harness(engine, worker_id=worker_id)

    await harness.record(server_id=server_id, state="running")
    await harness.record(server_id=server_id, state="stopped")

    assert harness.queue_empty()


@pytest.mark.parametrize(
    "geyser", [{"enabled": False}, {"side": "client"}], ids=["disabled", "client_side"]
)
async def test_a_geyser_the_server_does_not_load_dispatches_neither(
    engine: AsyncEngine, geyser: dict[str, Any]
) -> None:
    # A disabled or client-only Geyser keeps bedrock_port but is not listening on
    # RakNet, so the tunnel dispatch is skipped -- open and close alike.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, **geyser))
    harness = _Harness(engine, worker_id=worker_id)

    await harness.record(server_id=server_id, state="running")
    await harness.record(server_id=server_id, state="stopped")

    assert harness.queue_empty()


async def test_a_running_server_gets_a_close_and_no_open_with_the_gate_off(
    engine: AsyncEngine,
) -> None:
    # Its port was allocated while the gate was on.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id))
    harness = _Harness(engine, worker_id=worker_id, bedrock_enabled=False)

    await harness.record(server_id=server_id, state="running")

    command = (await harness.queue.get()).api_command
    assert command.WhichOneof("command") == "close_bedrock_tunnel"
    assert harness.queue_empty()


async def test_open_skipped_when_no_relay_registered(engine: AsyncEngine) -> None:
    # Mirrors relay_server.py's analogous ResolveJoin guard: an OpenBedrockTunnel
    # with no registered relay endpoint would carry nothing useful, so it is
    # skipped (logged) rather than dispatched with a garbage endpoint.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id, registered=False)

    await harness.record(server_id=server_id, state="running")

    assert harness.queue_empty()


async def test_repeated_running_resync_redispatches_same_token(
    engine: AsyncEngine,
) -> None:
    # The Worker re-emits running on any control-plane reconnect (ResyncStatus), so the
    # open is re-dispatched -- but it must carry the SAME token: minting a fresh one on
    # a benign blip would silently rotate the live tunnel's credential and break the
    # whole-lifetime validity the Worker's redial relies on.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)

    await harness.record(server_id=server_id, state="running")
    first = await harness.queue.get()
    await harness.record(server_id=server_id, state="running")
    second = await harness.queue.get()

    assert first.api_command.WhichOneof("command") == "open_bedrock_tunnel"
    assert second.api_command.WhichOneof("command") == "open_bedrock_tunnel"
    token = first.api_command.open_bedrock_tunnel.token
    assert second.api_command.open_bedrock_tunnel.token == token
    assert harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=token
    )


async def test_stop_then_start_rotates_token(engine: AsyncEngine) -> None:
    # Rotation is intended across a genuine stop->start: the close invalidates the first
    # credential and the next running mints a fresh one.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)

    await harness.record(server_id=server_id, state="running")
    first_token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token
    await harness.record(server_id=server_id, state="stopped")
    await harness.queue.get()  # the CloseBedrockTunnel
    await harness.record(server_id=server_id, state="running")
    second_token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token

    assert second_token != first_token
    assert not harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=first_token
    )
    assert harness.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=second_token
    )


async def test_api_restart_convergence_mints_fresh_and_redispatches(
    engine: AsyncEngine,
) -> None:
    # After an API restart the in-memory BedrockTunnelTable is empty, but the
    # reconnecting Worker re-emits running (ResyncStatus), which re-drives the open: the
    # fresh process mints a new token and re-dispatches. This is the restart order where
    # the relay registers first; the Worker keeps its live tunnel and takes the new
    # token.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)

    await harness.record(server_id=server_id, state="running")
    first_token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token

    # A fresh process: same control-plane stream, but a brand-new (empty)
    # token table -- the API forgot what it had minted -- and the relay has
    # registered with it before the Worker's resync, so it finds no server
    # observed running to reopen.
    restarted = await harness.restart()
    await restarted.relay_registers()
    assert restarted.queue_empty()
    await restarted.record(server_id=server_id, state="running")

    message = await harness.queue.get()
    assert message.api_command.WhichOneof("command") == "open_bedrock_tunnel"
    fresh_token = message.api_command.open_bedrock_tunnel.token
    assert fresh_token != first_token
    assert restarted.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=fresh_token
    )


async def test_relay_register_after_resync_reopens_live_tunnel(
    engine: AsyncEngine,
) -> None:
    # The restart order where the Worker's resync reaches a restarted API
    # before the relay's Register: the resync opens nothing, since no relay is
    # registered yet, so the Register must send the open, with a token the new
    # process knows. The Worker keeps its live tunnel and takes the token.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    await harness.record(server_id=server_id, state="running")
    first_token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token

    restarted = await harness.restart()
    await restarted.record(server_id=server_id, state="running")
    assert restarted.queue_empty()
    await restarted.relay_registers()

    message = restarted.queue.get_nowait()
    assert message.api_command.WhichOneof("command") == "open_bedrock_tunnel"
    open_cmd = message.api_command.open_bedrock_tunnel
    assert open_cmd.relay_endpoint == f"relay.example.com:{_BEDROCK_TUNNEL_PORT}"
    assert open_cmd.bedrock_port == _BEDROCK_PORT
    assert open_cmd.token != first_token
    assert restarted.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=open_cmd.token
    )
    assert restarted.queue_empty()


async def test_worker_reconnect_after_reopen_resends_same_token(
    engine: AsyncEngine,
) -> None:
    # After the Register's reopen, the Worker's next reconnect
    # reports running again. That must re-send the reopen's token, so the
    # Worker sees an unchanged spec and leaves its live tunnel alone.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    await harness.record(server_id=server_id, state="running")
    await harness.queue.get()

    restarted = await harness.restart()
    await restarted.record(server_id=server_id, state="running")
    await restarted.relay_registers()
    reopened = restarted.queue.get_nowait().api_command.open_bedrock_tunnel.token

    await restarted.record(server_id=server_id, state="running")

    resent = restarted.queue.get_nowait().api_command.open_bedrock_tunnel
    assert resent.token == reopened


async def test_reopen_skips_server_no_longer_running(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A server whose stop commits between the reopen's listing and
    # its open gets no open. The reopen re-reads the row under the server's
    # lock and sees the stop, so no token is minted after the stop's close.
    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    await harness.record(server_id=server_id, state="running")
    await harness.queue.get()

    listing = SqlAlchemyServerRepository.list_observed_running_bedrock
    listed_ids: list[ServerId] = []

    async def stop_after_listing(self: SqlAlchemyServerRepository) -> list[Server]:
        listed = await listing(self)
        listed_ids.extend(server.id for server in listed)
        await harness.record(server_id=server_id, state="stopped")
        return listed

    monkeypatch.setattr(
        SqlAlchemyServerRepository, "list_observed_running_bedrock", stop_after_listing
    )

    await harness.syncer.reopen_running(set())

    assert listed_ids == [server_id]
    close = harness.queue.get_nowait()
    assert close.api_command.WhichOneof("command") == "close_bedrock_tunnel"
    assert harness.queue_empty()


async def test_reopen_continues_past_a_server_whose_read_fails(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failure on one server during the Register's reopen does not cost the
    # other running servers their open.
    worker_id = uuid.uuid4()
    server_ids = [
        await _create_running_server(engine, bedrock_port=port, worker_id=worker_id)
        for port in (_BEDROCK_PORT, _BEDROCK_PORT + 1)
    ]
    for server_id in server_ids:
        await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    restarted = await harness.restart()
    for server_id in server_ids:
        await restarted.record(server_id=server_id, state="running")
    assert restarted.queue_empty()

    read = SqlAlchemyServerRepository.get_by_id
    failed: list[ServerId] = []

    async def first_read_fails(
        self: SqlAlchemyServerRepository, server_id: ServerId
    ) -> Server | None:
        if not failed:
            failed.append(server_id)
            raise RuntimeError("row read failed")
        return await read(self, server_id)

    monkeypatch.setattr(SqlAlchemyServerRepository, "get_by_id", first_read_fails)

    await restarted.relay_registers()

    (other,) = [server_id for server_id in server_ids if server_id not in failed]
    message = restarted.queue.get_nowait()
    assert message.api_command.open_bedrock_tunnel.server_id == str(other.value)
    assert restarted.queue_empty()


async def _restarted_after_resync(
    engine: AsyncEngine,
) -> tuple[_Harness, ServerId, str]:
    """An API restart where the Worker's resync came before the relay's Register.

    Returns the restarted process, its one running Bedrock server, and the
    token the old process sent for it.
    """

    worker_id = uuid.uuid4()
    server_id = await _create_running_server(
        engine, bedrock_port=_BEDROCK_PORT, worker_id=worker_id
    )
    await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    await harness.record(server_id=server_id, state="running")
    old_token = (await harness.queue.get()).api_command.open_bedrock_tunnel.token
    restarted = await harness.restart()
    await restarted.record(server_id=server_id, state="running")
    assert restarted.queue_empty()
    return restarted, server_id, old_token


def _assert_reopened_with_fresh_token(
    restarted: _Harness, server_id: ServerId, old_token: str
) -> None:
    command = restarted.queue.get_nowait().api_command
    assert command.server_id == str(server_id.value)
    token = command.open_bedrock_tunnel.token
    assert token != old_token
    assert restarted.bedrock_tunnel_table.validate(
        server_id=str(server_id.value), bedrock_port=_BEDROCK_PORT, token=token
    )
    assert restarted.queue_empty()


async def test_register_retries_reopen_after_one_that_failed_first(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first Register after the restart fails before its reopen, at its
    # orphan-session close. The relay's retry must send the open.
    restarted, server_id, old_token = await _restarted_after_resync(engine)
    close_absent = ServersSessionSink.close_absent
    calls: list[None] = []

    async def first_close_fails(
        self: ServersSessionSink,
        *,
        active_session_ids: list[str],
        ended_at: dt.datetime,
    ) -> int:
        calls.append(None)
        if len(calls) == 1:
            raise RuntimeError("orphan close failed")
        return await close_absent(
            self, active_session_ids=active_session_ids, ended_at=ended_at
        )

    monkeypatch.setattr(ServersSessionSink, "close_absent", first_close_fails)

    with pytest.raises(RuntimeError):
        await restarted.relay_registers()
    assert restarted.queue_empty()
    await restarted.relay_registers()

    _assert_reopened_with_fresh_token(restarted, server_id, old_token)


async def test_register_retries_reopen_after_one_cancelled_during_it(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The relay's deadline cancels the first Register in the middle of its
    # reopen. The relay's retry must send the open.
    restarted, server_id, old_token = await _restarted_after_resync(engine)
    read = SqlAlchemyServerRepository.get_by_id
    entered = asyncio.Event()

    async def first_read_hangs(
        self: SqlAlchemyServerRepository, server_id: ServerId
    ) -> Server | None:
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        return await read(self, server_id)

    monkeypatch.setattr(SqlAlchemyServerRepository, "get_by_id", first_read_hangs)

    register = asyncio.create_task(restarted.relay_registers())
    await asyncio.wait_for(entered.wait(), 5)
    register.cancel()
    with pytest.raises(asyncio.CancelledError):
        await register
    assert restarted.queue_empty()
    await restarted.relay_registers()

    _assert_reopened_with_fresh_token(restarted, server_id, old_token)


async def test_register_retries_reopen_after_its_listing_failed(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first Register's reopen cannot list the running servers. That
    # Register still succeeds, and the relay's next one must send the open.
    restarted, server_id, old_token = await _restarted_after_resync(engine)
    listing = SqlAlchemyServerRepository.list_observed_running_bedrock
    calls: list[None] = []

    async def first_listing_fails(self: SqlAlchemyServerRepository) -> list[Server]:
        calls.append(None)
        if len(calls) == 1:
            raise RuntimeError("listing failed")
        return await listing(self)

    monkeypatch.setattr(
        SqlAlchemyServerRepository, "list_observed_running_bedrock", first_listing_fails
    )

    await restarted.relay_registers()
    assert restarted.queue_empty()
    await restarted.relay_registers()

    _assert_reopened_with_fresh_token(restarted, server_id, old_token)


async def test_register_returns_when_its_reopen_runs_out_of_time(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first Register's reopen stalls past the time Register gives it, as
    # on a slow database. That Register must still answer the relay before
    # the relay's deadline, and the relay's next Register must send the open.
    restarted, server_id, old_token = await _restarted_after_resync(engine)
    read = SqlAlchemyServerRepository.get_by_id
    stalled = asyncio.Event()

    async def first_read_stalls(
        self: SqlAlchemyServerRepository, server_id: ServerId
    ) -> Server | None:
        if not stalled.is_set():
            stalled.set()
            await asyncio.Event().wait()
        return await read(self, server_id)

    monkeypatch.setattr(SqlAlchemyServerRepository, "get_by_id", first_read_stalls)

    with monkeypatch.context() as budget:
        budget.setattr(relay_server, "_REOPEN_BUDGET_SECONDS", 0.2)
        await asyncio.wait_for(restarted.relay_registers(), 5)
    assert stalled.is_set()
    assert restarted.queue_empty()
    await restarted.relay_registers()

    _assert_reopened_with_fresh_token(restarted, server_id, old_token)


async def test_registers_whose_reopens_run_out_of_time_open_every_server(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # While the database stays slow, each Register's reopen gets through one
    # server and then runs out of the time Register gives it. Successive
    # Registers must still send the open of every running server, not the
    # open of the same first server each time.
    worker_id = uuid.uuid4()
    server_ids = [
        await _create_running_server(engine, bedrock_port=port, worker_id=worker_id)
        for port in (_BEDROCK_PORT, _BEDROCK_PORT + 1, _BEDROCK_PORT + 2)
    ]
    for server_id in server_ids:
        await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    restarted = await harness.restart()
    for server_id in server_ids:
        await restarted.record(server_id=server_id, state="running")
    assert restarted.queue_empty()

    read = SqlAlchemyServerRepository.get_by_id
    reads_left = [0]

    async def one_read_per_register(
        self: SqlAlchemyServerRepository, server_id: ServerId
    ) -> Server | None:
        if not reads_left[0]:
            await asyncio.Event().wait()
        reads_left[0] -= 1
        return await read(self, server_id)

    monkeypatch.setattr(SqlAlchemyServerRepository, "get_by_id", one_read_per_register)
    monkeypatch.setattr(relay_server, "_REOPEN_BUDGET_SECONDS", 0.5)
    opened: set[str] = set()
    for _ in range(len(server_ids) + 2):
        reads_left[0] = 1
        await asyncio.wait_for(restarted.relay_registers(), 5)
        while not restarted.queue_empty():
            opened.add(restarted.queue.get_nowait().api_command.server_id)

    assert opened == {str(server_id.value) for server_id in server_ids}


async def test_register_that_restores_a_registration_reopens_every_server(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The registration goes A, B, A while A's reopen is incomplete, and B's
    # Register fails before its reopen. A server the reopen under A handled
    # was sent B's endpoint and CA in between, by its own running report. The
    # Register that restores A must send it A's again.
    worker_id = uuid.uuid4()
    server_ids = [
        await _create_running_server(engine, bedrock_port=port, worker_id=worker_id)
        for port in (_BEDROCK_PORT, _BEDROCK_PORT + 1)
    ]
    for server_id in server_ids:
        await _add_plugin(engine, _geyser_plugin(server_id, enabled=True))
    harness = _Harness(engine, worker_id=worker_id)
    restarted = await harness.restart()
    for server_id in server_ids:
        await restarted.record(server_id=server_id, state="running")
    assert restarted.queue_empty()
    last_open: dict[str, tuple[str, str]] = {}

    def take_opens() -> list[str]:
        opened = []
        while not restarted.queue_empty():
            command = restarted.queue.get_nowait().api_command
            sent = command.open_bedrock_tunnel
            last_open[command.server_id] = (sent.relay_endpoint, sent.tls_ca_pem)
            opened.append(command.server_id)
        return opened

    read = SqlAlchemyServerRepository.get_by_id
    reads_left = [1]

    async def one_read_then_stall(
        self: SqlAlchemyServerRepository, server_id: ServerId
    ) -> Server | None:
        if not reads_left[0]:
            await asyncio.Event().wait()
        reads_left[0] -= 1
        return await read(self, server_id)

    with monkeypatch.context() as slow:
        slow.setattr(SqlAlchemyServerRepository, "get_by_id", one_read_then_stall)
        slow.setattr(relay_server, "_REOPEN_BUDGET_SECONDS", 0.5)
        await asyncio.wait_for(restarted.relay_registers(), 5)
    (handled,) = take_opens()

    async def close_fails(
        self: ServersSessionSink,
        *,
        active_session_ids: list[str],
        ended_at: dt.datetime,
    ) -> int:
        raise RuntimeError("orphan close failed")

    with monkeypatch.context() as failing:
        failing.setattr(ServersSessionSink, "close_absent", close_fails)
        with pytest.raises(RuntimeError):
            await restarted.servicer.Register(
                relay_pb.RegisterRequest(
                    tunnel_endpoint="relay-b.example.com:25665",
                    tunnel_ca_pem="CA-PEM-B",
                ),
                _RelayContext(),
            )
    await restarted.record(server_id=ServerId(uuid.UUID(handled)), state="running")
    assert take_opens() == [handled]
    assert last_open[handled][1] == "CA-PEM-B"

    await restarted.relay_registers()
    take_opens()

    a_endpoint = f"relay.example.com:{_BEDROCK_TUNNEL_PORT}"
    assert last_open == {
        str(server_id.value): (a_endpoint, _RELAY_CA_PEM) for server_id in server_ids
    }
