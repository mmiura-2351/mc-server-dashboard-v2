"""Unit tests for :class:`ServersLateSnapshotResultSink`, the control-plane seam.

A worker id is enforced to be a UUID at registration (issue #99), and server ids
are DB-issued UUIDs. A non-UUID reaching the sink is an invariant violation at the
control-plane seam; the sink must surface it loudly (an error log) instead of
silently clearing nothing. The parse check runs before the session factory opens,
so those tests never touch a database: the factory raises if ever called.

A well-formed call must carry the whole result across to the use case, the
Worker's failure detail included (issue #2766) — this delegation is the seam that
would otherwise drop it, leaving the release log with no cause to name. That test
substitutes the UnitOfWork the sink builds per call, so the real use case and its
release log run over in-memory fakes rather than a database.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import NoReturn, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mc_server_dashboard_api.fleet.domain.control_plane import (
    CommandResultCode,
    TransferFailureReason,
)
from mc_server_dashboard_api.servers.adapters import (
    late_snapshot_result_sink as sink_module,
)
from mc_server_dashboard_api.servers.adapters.late_snapshot_result_sink import (
    ServersLateSnapshotResultSink,
)
from mc_server_dashboard_api.servers.application.stop_convergence import (
    StopConvergenceGuard,
)
from mc_server_dashboard_api.servers.application.unannounced_refusals import (
    UnannouncedRefusals,
)
from mc_server_dashboard_api.servers.application.unrecorded_stops import (
    UnrecordedStops,
)
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.value_objects import (
    CommunityId,
    DesiredState,
    FinalSnapshotRefusal,
    ObservedState,
    ServerId,
    ServerName,
    ServerType,
    WorkerId,
)
from tests.servers.fakes import (
    FakeClock,
    FakeControlPlane,
    FakeStoreGenerationReader,
    FakeUnitOfWork,
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
# The instant the late result was read, before the sink's clock reads ``_NOW``
# (issue #4117).
_READ_AT = _NOW - dt.timedelta(seconds=1)
_UUID = "22222222-2222-2222-2222-222222222222"


def _exploding_factory() -> NoReturn:  # pragma: no cover - asserts it never opens
    raise AssertionError("session factory must not open on a parse failure")


def _sink(
    unrecorded_stops: UnrecordedStops | None = None,
    unannounced_refusals: UnannouncedRefusals | None = None,
) -> ServersLateSnapshotResultSink:
    factory = cast(async_sessionmaker[AsyncSession], _exploding_factory)
    return ServersLateSnapshotResultSink(
        factory,
        store_generation=FakeStoreGenerationReader(),
        control_plane=FakeControlPlane(),
        clock=FakeClock(_NOW),
        stop_convergence=StopConvergenceGuard(),
        unrecorded_stops=unrecorded_stops or UnrecordedStops(),
        unannounced_refusals=unannounced_refusals or UnannouncedRefusals(),
    )


def _held_server(server_id: uuid.UUID, worker_id: uuid.UUID) -> Server:
    """A row held at (stopped, stopped, assigned) — what the late clear releases."""

    return Server(
        id=ServerId(server_id),
        community_id=CommunityId(uuid.uuid4()),
        name=ServerName("survival"),
        mc_edition="java",
        mc_version="1.21.1",
        server_type=ServerType.VANILLA,
        config={},
        desired_state=DesiredState.STOPPED,
        observed_state=ObservedState.STOPPED,
        observed_at=None,
        assigned_worker_id=WorkerId(worker_id),
        created_at=_NOW,
        updated_at=_NOW,
    )


async def test_clear_logs_on_non_uuid_server_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR):
        await _sink().clear_held_assignment_on_late_snapshot(
            server_id="server-1",
            worker_id=_UUID,
            code=CommandResultCode.TRANSFER_FAILED,
            message="transfer_failed",
            transfer_failure_reason=TransferFailureReason.UNSPECIFIED,
            received_at=_READ_AT,
        )
    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_clear_logs_on_non_uuid_worker_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.ERROR):
        await _sink().clear_held_assignment_on_late_snapshot(
            server_id=_UUID,
            worker_id="worker-1",
            code=CommandResultCode.OK,
            message=None,
            transfer_failure_reason=TransferFailureReason.UNSPECIFIED,
            received_at=_READ_AT,
        )
    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_clear_carries_the_worker_message_into_the_release_error(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #2766: the Worker's failure detail is the only text that names WHY the
    # late snapshot failed — here the compose-internal data-plane URL a second-host
    # worker was handed (#2595/#2765). This delegation is the seam that dropped it,
    # so drive the real adapter with well-formed ids and assert the detail comes out
    # of the real use case's release ERROR, verbatim. Only the per-call UnitOfWork is
    # substituted (in-memory fakes, no database); everything from the parse through
    # the log is production code.
    server_id, worker_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_held_server(server_id, worker_id))
    monkeypatch.setattr(
        sink_module, "SqlAlchemyUnitOfWork", lambda _factory, _events: uow
    )
    detail = (
        "instancemanager: snapshot: datatransfer: snapshot request: Post "
        '"http://api:8000/api/data-plane/communities/c/servers/s/working-set": '
        "dial tcp: lookup api on 127.0.0.11:53: no such host"
    )

    with caplog.at_level(logging.WARNING):
        await _sink().clear_held_assignment_on_late_snapshot(
            server_id=str(server_id),
            worker_id=str(worker_id),
            code=CommandResultCode.TRANSFER_FAILED,
            message=detail,
            transfer_failure_reason=TransferFailureReason.UNSPECIFIED,
            received_at=_READ_AT,
        )

    assert any(
        record.levelno == logging.ERROR and detail in record.getMessage()
        for record in caplog.records
    )


async def test_a_release_that_fails_to_be_written_is_recorded_for_the_reconciler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #3441: a release this sink fails to write is retried only after an
    # outage (issue #3614), and only while the Worker's session lasts, so a failed
    # write would otherwise lose it until the full reconciler grace. The sink must
    # hand the use case the process-wide record the reconciler reads, so the
    # failure is recorded where it will be seen.
    server_id, worker_id = uuid.uuid4(), uuid.uuid4()

    class _DownUnitOfWork(FakeUnitOfWork):
        async def __aenter__(self) -> FakeUnitOfWork:
            raise ConnectionRefusedError("database is unreachable")

    monkeypatch.setattr(
        sink_module, "SqlAlchemyUnitOfWork", lambda _factory, _events: _DownUnitOfWork()
    )
    unrecorded = UnrecordedStops()

    with pytest.raises(ConnectionRefusedError):
        await _sink(unrecorded).clear_held_assignment_on_late_snapshot(
            server_id=str(server_id),
            worker_id=str(worker_id),
            code=CommandResultCode.OK,
            message=None,
            transfer_failure_reason=TransferFailureReason.UNSPECIFIED,
            received_at=_READ_AT,
        )

    # Recorded as the result was read, not as the sink handled it (issue #4117).
    assert unrecorded.recorded_at(ServerId(server_id)) == _READ_AT


@pytest.mark.parametrize(
    ("code", "refusal"),
    [
        (CommandResultCode.BUSY, FinalSnapshotRefusal.BUSY),
        (CommandResultCode.UNAVAILABLE, FinalSnapshotRefusal.UNAVAILABLE),
    ],
)
async def test_a_late_refusal_reaches_the_use_case_and_holds_the_row(
    monkeypatch: pytest.MonkeyPatch,
    code: CommandResultCode,
    refusal: FinalSnapshotRefusal,
) -> None:
    # Issue #3697: the result's code crosses the seam, so a late BUSY or
    # UNAVAILABLE keeps the row assigned and records the refusal.
    server_id, worker_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_held_server(server_id, worker_id))
    monkeypatch.setattr(
        sink_module, "SqlAlchemyUnitOfWork", lambda _factory, _events: uow
    )

    unrecorded = UnrecordedStops()

    await _sink(unrecorded).clear_held_assignment_on_late_snapshot(
        server_id=str(server_id),
        worker_id=str(worker_id),
        code=code,
        message="a leftover container may still run",
        transfer_failure_reason=TransferFailureReason.UNSPECIFIED,
        received_at=_READ_AT,
    )

    stored = uow.servers.by_id[ServerId(server_id)]
    assert stored.assigned_worker_id == WorkerId(worker_id)
    assert stored.final_snapshot_refusal is refusal
    assert unrecorded.recorded_at(ServerId(server_id)) == _READ_AT


async def test_a_late_release_forgets_the_refusal_owed_its_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue #4152: the sink must hand the use case the stops' process-wide
    # record of a refusal written unannounced, so a late release forgets it.
    server_id, worker_id = uuid.uuid4(), uuid.uuid4()
    uow = FakeUnitOfWork()
    uow.servers.seed(_held_server(server_id, worker_id))
    monkeypatch.setattr(
        sink_module, "SqlAlchemyUnitOfWork", lambda _factory, _events: uow
    )
    refusals = UnannouncedRefusals()
    refusals.record(ServerId(server_id))

    await _sink(unannounced_refusals=refusals).clear_held_assignment_on_late_snapshot(
        server_id=str(server_id),
        worker_id=str(worker_id),
        code=CommandResultCode.OK,
        message=None,
        transfer_failure_reason=TransferFailureReason.UNSPECIFIED,
        received_at=_READ_AT,
    )

    assert uow.servers.by_id[ServerId(server_id)].assigned_worker_id is None
    assert not refusals.pending(ServerId(server_id))
