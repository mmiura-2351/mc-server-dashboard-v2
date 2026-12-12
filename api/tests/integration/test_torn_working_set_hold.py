"""A server whose working set a Worker reports torn is held until an admin clears it.

Issue #3204: a Worker that finds a server's working set torn keeps it, and
refuses to launch it or hydrate over it. Its registration reports the set
(``HeldServer.torn``), and the API marks the server with that Worker, so that no
start is sent while the set may hold the only copy of the world: not to that
Worker, and not to another, which would boot the store's copy.

Runs only when ``MCD_TEST_DATABASE_URL`` is set; skipped otherwise (TESTING.md
Section 5). The registrations come over the real control-plane stream, and the
registration's database work runs through the real sink.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator

import pytest

from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.domain.value_objects import (
    WorkerId as FleetWorkerId,
)
from mc_server_dashboard_api.servers.adapters.server_state_sink import (
    ServersServerStateSink,
)
from mc_server_dashboard_api.servers.api.servers import _lifecycle_http_error
from mc_server_dashboard_api.servers.domain.control_plane import (
    CommandOutcome,
    CommandStatus,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.errors import WorkingSetTornError
from mc_server_dashboard_api.servers.domain.jar_provisioner import ProvisionedJar
from mc_server_dashboard_api.servers.domain.value_objects import WorkerId
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from tests.fleet.fakes import FakeClock, FakeServerStateSink
from tests.fleet.test_grpc_session import (
    _CREDENTIAL,
    _T0,
    _TIMEOUT,
    _WORKER_ID,
    _auth,
    _Harness,
    _register_message,
)
from tests.integration.test_lifecycle_scenarios import _load
from tests.integration.test_observed_state_status_events import (  # noqa: F401
    _received,
    _World,
    _write_running_intent,
    world,
)
from tests.servers.fakes import FakeControlPlane, FakeJarProvisioner

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_WORKER = uuid.UUID(_WORKER_ID)
_OTHER_WORKER = uuid.UUID("00000000-0000-4000-8000-0000000000b2")
_ANSWER_GUARD_SECONDS = 10.0


class _RealRegistrationSink(FakeServerStateSink):
    """Runs the registration's database work through the real sink."""

    def __init__(self, real: ServersServerStateSink) -> None:
        super().__init__()
        self._real = real

    async def running_assignment_ids(self, *, worker_id: str) -> dict[str, int]:
        return await self._real.running_assignment_ids(worker_id=worker_id)

    async def mark_worker_servers_unknown(
        self, *, worker_id: str, observed_at: dt.datetime | None = None
    ) -> None:
        await self._real.mark_worker_servers_unknown(
            worker_id=worker_id, observed_at=observed_at
        )

    async def mark_torn_working_sets(
        self, *, worker_id: str, server_ids: list[str]
    ) -> None:
        await self._real.mark_torn_working_sets(
            worker_id=worker_id, server_ids=server_ids
        )

    async def existing_server_ids(self, *, server_ids: list[str]) -> set[str]:
        return await self._real.existing_server_ids(server_ids=server_ids)


@pytest.fixture
async def harness(world: _World) -> AsyncIterator[_Harness]:  # noqa: F811
    h = _Harness(
        InMemoryWorkerRegistry(clock=FakeClock(_T0), heartbeat_timeout=_TIMEOUT),
        FakeClock(_T0),
        state_sink=_RealRegistrationSink(world.sink()),
    )
    try:
        yield h
    finally:
        await h.stop()
        if h.servicer is not None:
            await h.servicer.drain_teardowns()


class _MarkingJarProvisioner(FakeJarProvisioner):
    """The Worker's registration marks the server torn while its JAR is ensured.

    The mark runs through the real sink, as a registration runs it, after the
    start has read the row and before its flip.
    """

    def __init__(self, sink: ServersServerStateSink, server: Server) -> None:
        super().__init__()
        self._sink = sink
        self._server = server

    async def ensure(
        self,
        *,
        server_type: str,
        version: str,
        known_key: str | None,
        known_source: str | None = None,
    ) -> ProvisionedJar:
        await self._sink.mark_torn_working_sets(
            worker_id=_WORKER_ID, server_ids=[str(self._server.id.value)]
        )
        return await super().ensure(
            server_type=server_type,
            version=version,
            known_key=known_key,
            known_source=known_source,
        )


async def _register(
    harness: _Harness, *, held: dict[str, int], torn: tuple[str, ...]
) -> pb.ApiMessage:
    """Register the Worker over a new stream, end it, and return the ack."""

    stub = await (
        harness.new_stub() if harness.servicer is not None else harness.start()
    )
    call = stub.Session(metadata=_auth(_CREDENTIAL))
    await call.write(_register_message(held_servers=held, torn=torn))
    ack: pb.ApiMessage = await asyncio.wait_for(
        call.read(), timeout=_ANSWER_GUARD_SECONDS
    )
    await call.done_writing()
    # The session's teardown marks the Worker's servers unknown, and the call
    # ends only once it has (issue #4833): left in flight, that write lands in
    # whatever step the test takes next.
    await asyncio.wait_for(call.code(), timeout=_ANSWER_GUARD_SECONDS)
    return ack


async def _servers(world: _World) -> tuple[Server, Server, Server]:  # noqa: F811
    """An unassigned server, one assigned to the Worker, one to another Worker."""

    unassigned = await world.server("unassigned")
    own = await world.server("own", worker=_WORKER)
    elsewhere = await world.server("elsewhere", worker=_OTHER_WORKER)
    return unassigned, own, elsewhere


async def _torn_worker(world: _World, server: Server) -> WorkerId | None:  # noqa: F811
    row = await _load(world.engine, server.id)
    assert row is not None
    return row.working_set_torn_worker_id


async def test_a_registration_reporting_torn_sets_marks_their_servers(
    world: _World,  # noqa: F811
    harness: _Harness,
) -> None:
    # B1. Owner decision Q1: only a server that is unassigned or assigned to
    # the reporting Worker is marked, and the mark's status frame tells its
    # page. The sets are not recorded as held, and a deleted server's torn set
    # is reported back for the Worker to reclaim.
    unassigned, own, elsewhere = await _servers(world)
    deleted = str(uuid.uuid4())
    ids = [str(s.id.value) for s in (unassigned, own, elsewhere)] + [deleted]
    watching = world.watch(unassigned)

    ack = await _register(harness, held=dict.fromkeys(ids, 7), torn=tuple(ids))

    assert await _torn_worker(world, unassigned) == WorkerId(_WORKER)
    assert await _torn_worker(world, own) == WorkerId(_WORKER)
    assert await _torn_worker(world, elsewhere) is None
    assert [event.payload for event in await _received(watching)] == [
        {"working_set_torn_worker_id": _WORKER_ID}
    ]
    worker = FleetWorkerId(_WORKER_ID)
    assert all(harness.registry.held_generation(worker, sid) is None for sid in ids)
    assert list(ack.register_ack.unknown_held_server_ids) == [deleted]


async def test_a_start_after_an_api_restart_is_refused_for_a_marked_server(
    world: _World,  # noqa: F811
    harness: _Harness,
) -> None:
    # B2. A fresh unit of work and an empty registry, as after an API restart.
    # The server is pinned to a Worker other than the one that holds its set
    # (issue #4096): the start is refused for the mark, and places nothing.
    unassigned, _, _ = await _servers(world)
    sid = str(unassigned.id.value)
    await _register(harness, held={sid: 7}, torn=(sid,))
    async with world.uow() as uow:
        await uow.servers.update_pinned_worker(unassigned.id, WorkerId(_OTHER_WORKER))
        await uow.commit()
    cp = FakeControlPlane(place_to=WorkerId(_OTHER_WORKER))
    world.journal.clear()

    with pytest.raises(WorkingSetTornError) as excinfo:
        await world.start_server(cp)(
            community_id=world.community, server_id=unassigned.id
        )

    answer = _lifecycle_http_error(excinfo.value)
    assert (answer.status_code, answer.reason) == (409, "working_set_torn")
    assert "write" not in world.journal
    assert cp.dispatched == []
    assert cp.reserved == []


@pytest.mark.parametrize("path", ["__call__", "place_and_start"])
async def test_a_mark_written_during_a_start_refuses_its_placement(
    world: _World,  # noqa: F811
    path: str,
) -> None:
    # Issue #4809. The mark commits after the start has read the row and
    # before its flip: the user's start and the reconciler's placement of a
    # desired-running orphan alike place and dispatch nothing, and the mark
    # stands.
    server = await world.server("unassigned")
    if path == "place_and_start":
        async with world.uow() as uow:
            await _write_running_intent(uow, server)
            await uow.commit()
    cp = FakeControlPlane(place_to=WorkerId(_OTHER_WORKER))
    start = dataclasses.replace(
        world.start_server(cp),
        jar_provisioner=_MarkingJarProvisioner(world.sink(), server),
    )
    run = start if path == "__call__" else start.place_and_start

    with pytest.raises(WorkingSetTornError) as excinfo:
        await run(community_id=world.community, server_id=server.id)

    answer = _lifecycle_http_error(excinfo.value)
    assert (answer.status_code, answer.reason) == (409, "working_set_torn")
    assert cp.dispatched == []
    assert cp.released == cp.reserved == [(WorkerId(_OTHER_WORKER), server.id)]
    row = await _load(world.engine, server.id)
    assert row is not None
    assert row.assigned_worker_id is None
    assert row.working_set_torn_worker_id == WorkerId(_WORKER)


async def test_a_later_registration_and_a_stop_leave_the_mark(
    world: _World,  # noqa: F811
    harness: _Harness,
) -> None:
    # B5. Only a platform admin clears the mark: not the Worker's next
    # registration, which no longer reports the set, and not a stop's release,
    # even after a final snapshot that published.
    _, own, _ = await _servers(world)
    sid = str(own.id.value)
    await _register(harness, held={sid: 7}, torn=(sid,))

    await _register(harness, held={}, torn=())
    after_registration = await _torn_worker(world, own)
    cp = FakeControlPlane(
        outcomes={
            "stop": CommandOutcome(status=CommandStatus.SERVER_NOT_FOUND),
            "snapshot": CommandOutcome(status=CommandStatus.OK),
        }
    )
    await world.stop_server(cp)(community_id=world.community, server_id=own.id)

    row = await _load(world.engine, own.id)
    assert row is not None
    assert row.assigned_worker_id is None
    assert after_registration == WorkerId(_WORKER)
    assert row.working_set_torn_worker_id == WorkerId(_WORKER)
