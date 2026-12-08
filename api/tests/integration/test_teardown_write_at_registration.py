"""A teardown's failed mark-unknown is made at the Worker's next registration.

Issue #3745: when a session ends, its teardown marks the Worker's servers
``unknown``. If that write failed, nothing made it again before the Worker came
back, and the resync reports only the servers the Worker still holds. A server
the Worker had forgotten meanwhile kept reading its last report, for example
``running``, which no reconciler arm selects. The registration now repeats the
write before its ack, stamped with the previous session's end.

Issue #4463: a registration that supersedes a session still open had no write
to repeat, and the superseded session's teardown, stale by then, writes
nothing. That session now ends at the registration's instant, so the
registration makes the write, stamped with that instant.

Runs only when ``MCD_TEST_DATABASE_URL`` is set; skipped otherwise (TESTING.md
Section 5). Everything comes over the real control-plane stream into the real
database; only the teardown's write is made to fail, in the #3745 test. The
servicer, the registry and the sink share the world's clock, as they share the
wall clock in production.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from typing import Any

import pytest

from mc_server_dashboard_api.fleet.adapters.registry import InMemoryWorkerRegistry
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId
from mc_server_dashboard_api.servers.adapters.server_state_sink import (
    ServersServerStateSink,
)
from mc_server_dashboard_api.servers.domain.value_objects import ObservedState
from mcsd.controlplane.v1 import control_plane_pb2 as pb
from tests.fleet.fakes import FakeServerStateSink
from tests.fleet.test_grpc_session import (
    _TIMEOUT,
    _WORKER_ID,
    _Harness,
    _registered,
    _status_message,
    _wait_until,
)
from tests.integration.test_lifecycle_scenarios import _load
from tests.integration.test_observed_state_status_events import (  # noqa: F401
    _World,
    world,
)

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_WORKER = uuid.UUID(_WORKER_ID)
_ANSWER_GUARD_SECONDS = 10.0


class _RealSink(FakeServerStateSink):
    """The real sink, recording each report's answer."""

    def __init__(self, real: ServersServerStateSink) -> None:
        super().__init__()
        self._real = real
        self.applied: list[bool] = []

    async def running_assignment_ids(self, *, worker_id: str) -> dict[str, int]:
        return await self._real.running_assignment_ids(worker_id=worker_id)

    async def record_observed_state(
        self, *, server_id: str, worker_id: str, state: str, **frame: Any
    ) -> bool:
        applied = await self._real.record_observed_state(
            server_id=server_id, worker_id=worker_id, state=state, **frame
        )
        self.applied.append(applied)
        return applied

    async def mark_worker_servers_unknown(
        self, *, worker_id: str, observed_at: dt.datetime | None = None
    ) -> None:
        await self._real.mark_worker_servers_unknown(
            worker_id=worker_id, observed_at=observed_at
        )


class _FailingTeardownSink(_RealSink):
    """The real sink, except that the first mark-unknown, the teardown's, fails
    as on a database outage."""

    def __init__(self, real: ServersServerStateSink) -> None:
        super().__init__(real)
        self.teardown_failed = asyncio.Event()

    async def mark_worker_servers_unknown(
        self, *, worker_id: str, observed_at: dt.datetime | None = None
    ) -> None:
        if not self.teardown_failed.is_set():
            self.teardown_failed.set()
            raise ConnectionRefusedError("the database is down")
        await super().mark_worker_servers_unknown(
            worker_id=worker_id, observed_at=observed_at
        )


async def test_a_failed_teardown_write_is_made_at_the_next_registration(
    world: _World,  # noqa: F811
) -> None:
    # A and B run; C crashed before the drop. The Worker forgets B while it is
    # away, so the resync reports only A.
    a = await world.server("a", worker=_WORKER)
    b = await world.server("b", worker=_WORKER)
    c = await world.server("c", worker=_WORKER, reported="crashed")
    sink = _FailingTeardownSink(world.sink())
    clock = world.fleet_clock()
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    h = _Harness(registry, clock, state_sink=sink)
    try:
        stub = await h.start()
        old = await _registered(stub)
        await old.write(_status_message(str(a.id.value), pb.SERVER_STATE_RUNNING))
        await old.write(_status_message(str(b.id.value), pb.SERVER_STATE_RUNNING))
        await _wait_until(
            lambda: sink.applied == [True, True], "the reports were not applied"
        )
        await old.done_writing()
        await asyncio.wait_for(old.code(), timeout=_ANSWER_GUARD_SECONDS)
        await asyncio.wait_for(
            sink.teardown_failed.wait(), timeout=_ANSWER_GUARD_SECONDS
        )
        snapshot = registry.get(WorkerId(_WORKER_ID))
        assert snapshot is not None and snapshot.disconnected_at is not None
        ended_at = snapshot.disconnected_at

        new = await _registered(stub)
        await new.write(_status_message(str(a.id.value), pb.SERVER_STATE_RUNNING))
        await _wait_until(
            lambda: sink.applied[2:] == [True], "the resync was not applied"
        )
        # Read while the new session lives: its own teardown marks unknown.
        rows = [await _load(world.engine, server.id) for server in (a, b, c)]
        await new.done_writing()
        await asyncio.wait_for(new.code(), timeout=_ANSWER_GUARD_SECONDS)
    finally:
        await h.stop()
        if h.servicer is not None:
            await h.servicer.drain_teardowns()

    assert [row.observed_state if row else None for row in rows] == [
        ObservedState.RUNNING,
        ObservedState.UNKNOWN,
        ObservedState.CRASHED,
    ]
    assert rows[1] is not None and rows[1].observed_at == ended_at


async def test_a_registration_that_supersedes_an_open_session_makes_its_write(
    world: _World,  # noqa: F811
) -> None:
    # Issue #4463: the Worker redials while the API still holds its old stream
    # open, so no teardown has run, and the old session's own teardown, stale
    # once superseded, writes nothing. A and B run; C crashed before. The
    # Worker forgets B meanwhile, so the resync reports only A.
    a = await world.server("a", worker=_WORKER)
    b = await world.server("b", worker=_WORKER)
    c = await world.server("c", worker=_WORKER, reported="crashed")
    sink = _RealSink(world.sink())
    clock = world.fleet_clock()
    registry = InMemoryWorkerRegistry(clock=clock, heartbeat_timeout=_TIMEOUT)
    h = _Harness(registry, clock, state_sink=sink)
    try:
        stub = await h.start()
        old = await _registered(stub)
        await old.write(_status_message(str(a.id.value), pb.SERVER_STATE_RUNNING))
        await old.write(_status_message(str(b.id.value), pb.SERVER_STATE_RUNNING))
        await _wait_until(
            lambda: sink.applied == [True, True], "the reports were not applied"
        )

        new = await _registered(stub)
        snapshot = registry.get(WorkerId(_WORKER_ID))
        assert snapshot is not None and snapshot.disconnected_at is None
        registered_at = snapshot.registered_at
        await new.write(_status_message(str(a.id.value), pb.SERVER_STATE_RUNNING))
        await _wait_until(
            lambda: sink.applied[2:] == [True], "the resync was not applied"
        )
        # The old stream ends at last: a stale teardown.
        await old.done_writing()
        await asyncio.wait_for(old.code(), timeout=_ANSWER_GUARD_SECONDS)
        # Read while the new session lives: its own teardown marks unknown.
        rows = [await _load(world.engine, server.id) for server in (a, b, c)]
        await new.done_writing()
        await asyncio.wait_for(new.code(), timeout=_ANSWER_GUARD_SECONDS)
    finally:
        await h.stop()
        if h.servicer is not None:
            await h.servicer.drain_teardowns()

    assert [row.observed_state if row else None for row in rows] == [
        ObservedState.RUNNING,
        ObservedState.UNKNOWN,
        ObservedState.CRASHED,
    ]
    assert rows[1] is not None and rows[1].observed_at == registered_at
