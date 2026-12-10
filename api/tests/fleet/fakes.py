"""In-memory test doubles for the fleet context (TESTING.md Section 4).

The entity-copy rule the servers/identity/community fakes follow (#2516, #2549)
does not reach here: none of these doubles is a repository stand-in that stores
an entity and hands it back. ``FakeServerStateSink`` and
``RecordingRealTimeEvents`` record primitive tuples and ``frozen=True``
``RealTimeEvent`` values; the live registry the fleet tests drive is the real
``InMemoryWorkerRegistry`` adapter, not a fake, and ``Worker`` is itself
``frozen=True``. No boundary here can leak a caller reference, so there is
nothing for a copy to protect (the ``FakeGameSessionRepository`` reasoning of
PR #2548, applied to a whole context).
"""

from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Collection

from mc_server_dashboard_api.core.domain.health import DatabasePing
from mc_server_dashboard_api.fleet.domain.clock import Clock
from mc_server_dashboard_api.fleet.domain.drain_store import WorkerDrainStore
from mc_server_dashboard_api.fleet.domain.entities import Worker
from mc_server_dashboard_api.fleet.domain.real_time_events import (
    EventStream,
    EventSubscription,
    RealTimeEvent,
    RealTimeEvents,
)
from mc_server_dashboard_api.fleet.domain.registry import (
    SessionToken,
    WorkerRegistry,
)
from mc_server_dashboard_api.fleet.domain.server_state_sink import ServerStateSink
from mc_server_dashboard_api.fleet.domain.value_objects import (
    DriverKind,
    HostResources,
    WorkerCapabilities,
    WorkerId,
)


class FakeClock(Clock):
    def __init__(self, now: dt.datetime) -> None:
        self._now = now

    def set(self, now: dt.datetime) -> None:
        self._now = now

    def now(self) -> dt.datetime:
        return self._now


class FakeDatabasePing(DatabasePing):
    """Answers the probes with ``answers`` in turn, then ``reachable``; counts them."""

    def __init__(
        self, *, reachable: bool = True, answers: list[bool] | None = None
    ) -> None:
        self.reachable = reachable
        self._answers = list(answers or [])
        self.calls = 0

    async def is_reachable(self) -> bool:
        self.calls += 1
        if self._answers:
            return self._answers.pop(0)
        return self.reachable


class FakeWorkerDrainStore(WorkerDrainStore):
    """In-memory drain record; ``fail`` makes every write raise, as a failed commit."""

    def __init__(self) -> None:
        self.ids: set[WorkerId] = set()
        self.fail = False

    async def drain(self, worker_id: WorkerId) -> None:
        if self.fail:
            raise RuntimeError("forced drain store failure")
        self.ids.add(worker_id)

    async def undrain(self, worker_id: WorkerId) -> None:
        if self.fail:
            raise RuntimeError("forced drain store failure")
        self.ids.discard(worker_id)

    async def drained(self) -> frozenset[WorkerId]:
        return frozenset(self.ids)


class FakeServerStateSink(ServerStateSink):
    """Records control-plane reconciliation calls; configurable running tally.

    The servicer drives this on a StatusChange (observed-state cache), on
    disconnect (mark unknown), and on register (rebuild assignment count).
    """

    def __init__(
        self,
        *,
        running_ids: dict[str, set[str]] | None = None,
        fail_observed_for: set[str] | None = None,
        always_fail_observed: bool = False,
        known_server_ids: set[str] | None = None,
    ) -> None:
        self.observed: list[tuple[str, str, str]] = []
        # The live status frame handed over with each report, as (server id,
        # payload, emitted_at): what the real adapter publishes once the write
        # is committed (issue #3212).
        self.status_frames: list[tuple[str, dict[str, object], dt.datetime | None]] = []
        self.unknown_for: list[str] = []
        # The stamp each mark-unknown was given: ``None`` for a teardown's,
        # which stamps when called; a registration passes the previous
        # session's end (issues #3745, #4463).
        self.unknown_stamps: list[dt.datetime | None] = []
        self.torn_marks: list[tuple[str, list[str]]] = []
        self.counted_for: list[str] = []
        self._running_ids = running_ids or {}
        # Server ids whose next record_observed_state call raises, simulating a
        # handler failure on one StatusChange that is not a database outage (an
        # outage's message is held, issue #3614); the id is dropped after raising
        # so a later report for the same server succeeds.
        self._fail_observed_for = fail_observed_for or set()
        # When set, every record_observed_state call raises, simulating a sink
        # that is permanently broken with an error that is not a database outage;
        # used to exercise the consecutive-failure containment cap (issue #807).
        self._always_fail_observed = always_fail_observed
        # The set of server ids the sink reports as existing (issue #924). When
        # None, all ids are treated as existing (the default for tests that do not
        # exercise the unknown-held-server path).
        self._known_server_ids = known_server_ids

    async def record_observed_state(
        self,
        *,
        server_id: str,
        worker_id: str,
        state: str,
        observed_at: dt.datetime,
        detail: str = "",
        reason: str = "",
        emitted_at: dt.datetime | None = None,
        retry: bool = False,
    ) -> bool:
        if self._always_fail_observed:
            raise RuntimeError("observed-state sink unavailable")
        if server_id in self._fail_observed_for:
            self._fail_observed_for.discard(server_id)
            raise RuntimeError("transient observed-state write failure")
        self.observed.append((server_id, worker_id, state))
        self.status_frames.append(
            (
                server_id,
                {"state": state, "detail": detail, "reason": reason},
                emitted_at,
            )
        )
        return True

    async def mark_worker_servers_unknown(
        self, *, worker_id: str, observed_at: dt.datetime | None = None
    ) -> None:
        self.unknown_for.append(worker_id)
        self.unknown_stamps.append(observed_at)

    async def mark_torn_working_sets(
        self, *, worker_id: str, server_ids: list[str]
    ) -> None:
        # The torn sets each registration reported, as (worker, ids) (#3204).
        self.torn_marks.append((worker_id, list(server_ids)))

    async def existing_server_ids(self, *, server_ids: list[str]) -> set[str]:
        if self._known_server_ids is None:
            return set(server_ids)
        # Match the real adapter's contract: unparseable (non-UUID) IDs are
        # treated as existing so they are never misclassified as deleted (issue
        # #924 review). Only IDs that parse as UUID and are NOT in the known set
        # are reported absent.
        import uuid

        result: set[str] = set()
        for sid in server_ids:
            try:
                uuid.UUID(sid)
            except ValueError:
                result.add(sid)  # unparseable -> safe (existing)
                continue
            if sid in self._known_server_ids:
                result.add(sid)
        return result

    async def running_assignment_ids(self, *, worker_id: str) -> dict[str, int]:
        self.counted_for.append(worker_id)
        # Configured by id only; declared memory is unset (0) for these fakes —
        # the rebuild's memory-restore path is exercised by the registry unit tests.
        return {server_id: 0 for server_id in self._running_ids.get(worker_id, set())}


class RecordingRealTimeEvents(RealTimeEvents):
    """Records every published event by server id; subscribe is unused here.

    The servicer-publish tests assert events flow from a fake session into this
    sink without the session path awaiting any subscriber consumption.
    """

    def __init__(self) -> None:
        self.published: list[tuple[str, RealTimeEvent]] = []

    def publish(self, *, server_id: str, event: RealTimeEvent) -> None:
        self.published.append((server_id, event))

    def publish_turn(
        self, server_ids: Collection[str]
    ) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    def subscribe(
        self, *, server_id: str, streams: frozenset[EventStream]
    ) -> EventSubscription:  # pragma: no cover - unused in these tests
        raise NotImplementedError

    def subscribe_all(
        self, *, streams: frozenset[EventStream]
    ) -> EventSubscription:  # pragma: no cover - unused in these tests
        raise NotImplementedError


def make_worker(
    *,
    worker_id: str = "worker-1",
    version: str = "1.0.0",
    at: dt.datetime,
    drivers: frozenset[DriverKind] = frozenset({DriverKind.CONTAINER}),
    max_servers: int = 4,
    resources: HostResources = HostResources(cpu_cores=8, memory_bytes=16_000_000_000),
) -> Worker:
    return Worker(
        id=WorkerId(worker_id),
        version=version,
        capabilities=WorkerCapabilities(
            drivers=drivers,
            max_servers=max_servers,
            resources=resources,
        ),
        registered_at=at,
        last_heartbeat_at=at,
    )


def register_rebuilt(registry: WorkerRegistry, worker: Worker) -> SessionToken:
    """Register ``worker`` and rebuild its assignments from an empty tally.

    What the gRPC session does before it acks a registration: until the rebuild
    lands, the Worker is no placement candidate (issue #4799).
    """

    session = registry.register(worker)
    registry.set_assignment(
        worker.id, session, {}, registry.assignment_epoch(worker.id)
    )
    return session
