"""A hydrate that fails after its headers ends as an incomplete transfer (#4812).

Once the ``200`` and the generation header are on the wire, only the framing can
still tell the Worker that the tar is not the whole working set: the chunked
body must end without its terminating ``0\\r\\n\\r\\n``. A body ended cleanly
short of the working set is one the Worker could unpack and start the server on.

Each test serves the app with the production server (uvicorn + h11) on a
loopback port, as ``tests/servers/test_download_mid_body_abort.py`` does, and
reads the hydrate as an HTTP client does. The route, its response, the app's
middleware and the server are the real ones; the store is an
:class:`ObjectStorage` over a :class:`FakeS3Store`.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterator

import httpx2
import pytest
import uvicorn
from fastapi import FastAPI

from mc_server_dashboard_api.dataplane.api import transfers
from mc_server_dashboard_api.dependencies import (
    WorkerAssignment,
    get_assigned_worker_lookup,
    get_resolved_jar_lookup,
    get_storage,
    get_transfer_semaphore,
    get_worker_credential,
)
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.value_objects import CommunityId, ServerId
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import tar_stream

_CREDENTIAL = "test-worker-credential"
# The Worker the server is assigned to, which names itself in each hydrate.
_WORKER = "3f0e9c4a-6b1d-4c7e-9a2f-8d5b1e0c7a64"
_COMMUNITY = uuid.uuid4()
_SERVER = uuid.uuid4()
_URL = f"/api/data-plane/communities/{_COMMUNITY}/servers/{_SERVER}/working-set"
_STALL_LOG = "hydrate download aborted: send stall"


class _Server(uvicorn.Server):
    """A uvicorn server that leaves the test process's signal handlers alone."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@contextlib.asynccontextmanager
async def _served(app: FastAPI) -> AsyncIterator[int]:
    """Serve ``app`` with the production server on a loopback port the OS picks."""

    server = _Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            http="h11",
            ws="none",
            lifespan="on",
            log_config=None,
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await task


async def _published(app: FastAPI, files: dict[str, bytes]) -> FakeS3Store:
    """Publish ``files`` as the server's working set and route the hydrate to it."""

    backing = FakeS3Store()
    storage = ObjectStorage(fake_s3_factory(backing))
    handle = await storage.begin_snapshot(CommunityId(_COMMUNITY), ServerId(_SERVER))
    await storage.write_snapshot(handle, tar_stream(files, chunk=1 << 20))
    await storage.commit_snapshot(handle)

    async def _no_jar(_c: uuid.UUID, _s: uuid.UUID) -> str | None:
        return None

    async def _assigned(_c: uuid.UUID, _s: uuid.UUID) -> WorkerAssignment:
        return WorkerAssignment(worker_id=_WORKER, awaiting_hydrate=False)

    semaphore = asyncio.Semaphore(1)
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_resolved_jar_lookup] = lambda: _no_jar
    app.dependency_overrides[get_assigned_worker_lookup] = lambda: _assigned
    app.dependency_overrides[get_worker_credential] = lambda: _CREDENTIAL
    app.dependency_overrides[get_transfer_semaphore] = lambda: semaphore
    return backing


async def _hydrate(
    app: FastAPI, *, resume: asyncio.Event | None = None
) -> tuple[int, httpx2.RemoteProtocolError | None]:
    """GET the hydrate; the status and the error the body read raised, if any.

    With ``resume``, the client reads nothing past the headers until it is set.
    """

    incomplete = None
    async with _served(app) as port:
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            headers = {"Authorization": f"Bearer {_CREDENTIAL}", "X-Worker-Id": _WORKER}
            async with client.stream("GET", _URL, headers=headers) as response:
                if resume is not None:
                    await asyncio.wait_for(resume.wait(), timeout=60)
                try:
                    async for _ in response.aiter_raw():
                        pass
                except httpx2.RemoteProtocolError as exc:
                    incomplete = exc
    return response.status_code, incomplete


async def test_a_store_read_failure_after_the_headers_is_an_incomplete_transfer(
    shared_app: FastAPI,
) -> None:
    # The object tar sends a member's header before it GETs the member, so a
    # failed GET of a 0-byte member cuts the tar at a member boundary.
    backing = await _published(
        shared_app,
        {
            "server.properties": b"motd=hi",
            "world/level.dat": b"overworld",
            "world_nether/empty.marker": b"",
            "world_nether/level.dat": b"nether",
        },
    )
    empty = next(k for k in backing.objects if k.endswith("/world_nether/empty.marker"))
    backing.read_aborts[empty] = [0]

    status, incomplete = await _hydrate(shared_app)

    assert status == 200
    assert incomplete is not None


async def test_a_send_stall_is_an_incomplete_transfer(
    shared_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(transfers, "_CHUNK_SEND_TIMEOUT", 0.3)
    # Far more than the loopback socket buffers hold, so a client that stops
    # reading stalls the API's send, and in many members, so it stalls inside
    # the tar rather than after its last chunk.
    files = {f"world/data/{i}.dat": bytes(1 << 20) for i in range(48)}
    await _published(shared_app, files)
    stalled = asyncio.Event()

    async def _watch() -> None:
        while not any(_STALL_LOG in r.getMessage() for r in caplog.records):
            await asyncio.sleep(0.05)
        stalled.set()

    caplog.set_level("WARNING", logger=transfers.__name__)
    watcher = asyncio.create_task(_watch())
    try:
        status, incomplete = await _hydrate(shared_app, resume=stalled)
    finally:
        watcher.cancel()

    assert status == 200
    assert incomplete is not None
