"""The control-plane gRPC server's lifespan start/stop path (app.py).

With ``control.enabled`` and a Worker credential, entering the FastAPI lifespan
starts the grpc.aio server on the same event loop and exposes it on
``app.state``; exiting the lifespan stops it. Driven against a real server bound
to an ephemeral port (``grpc_port=0``) so the test is deterministic and fast and
needs no fixed port — the bound port is read back and dialed to prove the server
actually serves, then proven closed after lifespan exit.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
import weakref

import grpc
import pytest
from grpc import aio

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.fleet.adapters.drain_store import (
    SqlAlchemyWorkerDrainStore,
)
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId
from mcsd.controlplane.v1.control_plane_pb2_grpc import WorkerServiceStub

_CREDENTIAL = "shared-worker-secret"


@pytest.fixture(autouse=True)
def _no_persisted_drains(monkeypatch: pytest.MonkeyPatch) -> None:
    # The lifespan reads the persisted drained set before the gRPC server starts;
    # these tests run with no database, so the read finds none.
    async def _drained(self: SqlAlchemyWorkerDrainStore) -> frozenset[WorkerId]:
        return frozenset()

    monkeypatch.setattr(SqlAlchemyWorkerDrainStore, "drained", _drained)


# Connection-level statuses that mean "the transport went away", not "the
# server made a per-call decision". Under full-suite load a channel can emit a
# GOAWAY (surfacing as INTERNAL/UNAVAILABLE) before the per-call abort's
# trailing status is read, masking the real rejection code.
_GOAWAY_CODES = frozenset({grpc.StatusCode.INTERNAL, grpc.StatusCode.UNAVAILABLE})


async def _rejection_code(
    port: int, metadata: list[tuple[str, str]]
) -> grpc.StatusCode:
    """Return the terminal status of a rejected ``Session``, GOAWAY-tolerant.

    The server's per-call abort is authoritative, but a connection-level GOAWAY
    can race it and surface as INTERNAL/UNAVAILABLE instead. That
    is a transport artifact, not the rejection: retry once on a *fresh* channel,
    which cannot inherit the prior connection's teardown. One retry is enough —
    two independent GOAWAYs back-to-back would itself be a real bug worth a
    failure.
    """

    async def _drive() -> grpc.StatusCode:
        async with aio.insecure_channel(f"127.0.0.1:{port}") as channel:
            call = WorkerServiceStub(channel).Session(metadata=metadata)
            with pytest.raises(aio.AioRpcError) as exc:
                await call.read()
            return exc.value.code()

    code = await _drive()
    if code in _GOAWAY_CODES:
        code = await _drive()
    return code


async def test_lifespan_starts_and_stops_grpc_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCD_API_CONTROL__ENABLED", "true")
    monkeypatch.setenv("MCD_API_CONTROL__WORKER_CREDENTIAL", _CREDENTIAL)
    # Bind an ephemeral port; the real factory's add_insecure_port returns the
    # OS-assigned port, which we capture to dial the running server.
    monkeypatch.setenv("MCD_API_SERVER__GRPC_PORT", "0")
    monkeypatch.setenv("MCD_API_SERVER__HOST", "127.0.0.1")

    # The server has no port getter; capture the OS-assigned port from the real
    # add_insecure_port return value so we can dial the running server.
    bound_port: int | None = None
    real_server = aio.server

    def _spy_server(*args: object, **kwargs: object) -> aio.Server:
        server = real_server(*args, **kwargs)
        real_add = server.add_insecure_port

        def _spy_add_insecure_port(address: str) -> int:
            nonlocal bound_port
            port = int(real_add(address))
            bound_port = port
            return port

        monkeypatch.setattr(server, "add_insecure_port", _spy_add_insecure_port)
        return server

    monkeypatch.setattr(aio, "server", _spy_server)

    app = create_app()
    async with app.router.lifespan_context(app):
        # The server object is published on app.state once started.
        assert isinstance(app.state.grpc_server, aio.Server)
        assert bound_port is not None and bound_port > 0

        # It actually serves: dial the ephemeral port and exercise the auth gate.
        code = await _rejection_code(bound_port, [("authorization", "Bearer wrong")])
        assert code == grpc.StatusCode.UNAUTHENTICATED

    # After lifespan exit the server is stopped: the port no longer accepts.
    async with aio.insecure_channel(f"127.0.0.1:{bound_port}") as channel:
        stub = WorkerServiceStub(channel)
        call = stub.Session(metadata=[("authorization", f"Bearer {_CREDENTIAL}")])
        with pytest.raises(aio.AioRpcError) as exc:
            await call.read()
        assert exc.value.code() == grpc.StatusCode.UNAVAILABLE


def _grpc_pollers() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name.endswith("(_poll_wrapper)")}


async def test_lifespan_exit_releases_the_stopped_grpc_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # grpc.aio runs one process-wide poller thread for as long as any aio server
    # or channel object is alive, so a stopped server the app still references
    # keeps that thread running for the app's lifetime. The poller
    # is shared, so only one this test started must go; collecting first keeps
    # an earlier test's unreclaimed garbage out of the baseline.
    monkeypatch.setenv("MCD_API_CONTROL__ENABLED", "true")
    monkeypatch.setenv("MCD_API_CONTROL__WORKER_CREDENTIAL", _CREDENTIAL)
    monkeypatch.setenv("MCD_API_SERVER__GRPC_PORT", "0")
    monkeypatch.setenv("MCD_API_SERVER__HOST", "127.0.0.1")
    gc.collect()
    pollers_before = _grpc_pollers()

    app = create_app()
    async with app.router.lifespan_context(app):
        server = weakref.ref(app.state.grpc_server)
        pollers_started = _grpc_pollers() - pollers_before
    gc.collect()

    assert server() is None
    # The collection releases the poller, but its thread can still be exiting
    # when gc.collect() returns. Wait a bounded time for the pollers this test
    # started to stop; one that never stops still fails.
    deadline = time.monotonic() + 10
    while any(t.is_alive() for t in pollers_started) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert not [t for t in pollers_started if t.is_alive()]


@pytest.mark.parametrize("blank", ["", "   "])
async def test_lifespan_binds_plaintext_when_insecure_with_blank_tls_pair(
    monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    # A blank ``${VAR}`` interpolation arrives as "" rather than unset. Under
    # control.tls.insecure=true a blank cert/key pair is no TLS material, so the
    # listener binds plaintext instead of failing on ``open("")``.
    monkeypatch.setenv("MCD_API_CONTROL__ENABLED", "true")
    monkeypatch.setenv("MCD_API_CONTROL__WORKER_CREDENTIAL", _CREDENTIAL)
    monkeypatch.setenv("MCD_API_CONTROL__TLS__INSECURE", "true")
    monkeypatch.setenv("MCD_API_CONTROL__TLS__CERT_FILE", blank)
    monkeypatch.setenv("MCD_API_CONTROL__TLS__KEY_FILE", blank)
    monkeypatch.setenv("MCD_API_SERVER__GRPC_PORT", "0")
    monkeypatch.setenv("MCD_API_SERVER__HOST", "127.0.0.1")

    insecure_binds: list[str] = []
    real_server = aio.server

    def _spy_server(*args: object, **kwargs: object) -> aio.Server:
        server = real_server(*args, **kwargs)
        real_add = server.add_insecure_port

        def _spy_add_insecure_port(address: str) -> int:
            insecure_binds.append(address)
            return int(real_add(address))

        monkeypatch.setattr(server, "add_insecure_port", _spy_add_insecure_port)
        return server

    monkeypatch.setattr(aio, "server", _spy_server)

    app = create_app()
    async with app.router.lifespan_context(app):
        assert insecure_binds == ["127.0.0.1:0"]
