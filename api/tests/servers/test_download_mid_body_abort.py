"""A download whose store fails mid-body ends as an incomplete transfer (#3321).

Once the ``200`` and its headers are on the wire, only the framing can still tell
a client that the body is not the whole file: a body short of its
``Content-Length``, or a chunked body without its terminating ``0\\r\\n\\r\\n``.
Each test serves the app with the production server (uvicorn + h11) on a
loopback port, makes the route's store stream fail after its first chunk, and
reads the response as an HTTP client does. What a client receives after the
headers is decided by the app's middleware stack and the server's socket
handling, which no in-process ASGI call shows.

The use cases are doubles that hand the route a stream which yields one chunk
and then raises the error the route's store seam raises for an outage. The
route, its response, the app's middleware and the server are the real ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass

import httpx2
import pytest
import uvicorn
from fastapi import FastAPI

from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    AuthUser,
    CommunityId,
    Permission,
    ResourceRef,
    UserId,
)
from mc_server_dashboard_api.dependencies import (
    get_authenticate_request,
    get_current_user,
    get_download_backup,
    get_download_client_modpack,
    get_download_file,
    get_download_resource_pack,
    get_export_server,
    get_membership_visibility,
    get_permission_checker,
)
from mc_server_dashboard_api.identity.application.authenticate_request import (
    Authentication,
)
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.servers.application.export_import import ServerExport
from mc_server_dashboard_api.servers.domain.errors import (
    BackupStorageUnavailableError,
    PluginCacheStorageUnavailableError,
    ResourcePackStorageUnavailableError,
    ServerFileStorageUnavailableError,
)
from mc_server_dashboard_api.servers.domain.resource_pack import (
    ResourcePack,
    ResourcePackId,
)
from tests.identity.fakes import make_user

_FIRST = b"PK\x03\x04" + b"x" * 4092
# What a Content-Length route declares: twice what the store delivers.
_SIZE = 2 * len(_FIRST)
_NOW = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
_STREAMING_LOGGER = "mc_server_dashboard_api.http_streaming"


def _failing_after_first_chunk(error: Exception) -> AsyncIterator[bytes]:
    """A store stream that delivers one chunk and then has an outage."""

    async def _gen() -> AsyncIterator[bytes]:
        yield _FIRST
        raise error

    return _gen()


class _DirZip:
    async def is_dir(self, **_: object) -> bool:
        return True

    async def dir_zip(self, **_: object) -> AsyncIterator[bytes]:
        return _failing_after_first_chunk(ServerFileStorageUnavailableError())


class _ClientModpack:
    async def __call__(self, **_: object) -> AsyncIterator[bytes]:
        return _failing_after_first_chunk(PluginCacheStorageUnavailableError())


class _Export:
    async def __call__(self, **_: object) -> ServerExport:
        return ServerExport(
            server_name="survival",
            stream=_failing_after_first_chunk(ServerFileStorageUnavailableError()),
        )


class _Backup:
    async def resolve(self, **_: object) -> object:
        return object()

    async def archive_size(self, **_: object) -> int:
        return _SIZE

    def archive_stream(self, **_: object) -> AsyncIterator[bytes]:
        return _failing_after_first_chunk(BackupStorageUnavailableError())


_PACK = ResourcePack(
    id=ResourcePackId(uuid.uuid4()),
    filename="pack.zip",
    display_name="Pack",
    description=None,
    sha1_hash="0" * 40,
    sha256_hash="0" * 64,
    size_bytes=_SIZE,
    uploaded_by=uuid.uuid4(),
    created_at=_NOW,
    updated_at=_NOW,
)


class _ResourcePack:
    async def __call__(
        self, **_: object
    ) -> tuple[AsyncIterator[bytes], ResourcePack, int]:
        stream = _failing_after_first_chunk(ResourcePackStorageUnavailableError())
        return stream, _PACK, _SIZE


_SERVER = uuid.uuid4()
_SERVER_PATH = f"/api/communities/{uuid.uuid4()}/servers/{_SERVER}"


@dataclass(frozen=True)
class _Case:
    route: str
    url: str
    dependency: Callable[..., object]
    use_case: object
    # The route's ``Content-Length``; ``None`` for a chunked body.
    declared: int | None
    # The path parameter that names what was being downloaded.
    subject: str


_CASES = {
    "dir-zip": _Case(
        route="/api/communities/{community_id}/servers/{server_id}/files/download",
        url=f"{_SERVER_PATH}/files/download?path=world",
        dependency=get_download_file,
        use_case=_DirZip(),
        declared=None,
        subject=f"server_id={_SERVER}",
    ),
    "client-mods": _Case(
        route="/api/communities/{community_id}/servers/{server_id}/client-mods/download",
        url=f"{_SERVER_PATH}/client-mods/download",
        dependency=get_download_client_modpack,
        use_case=_ClientModpack(),
        declared=None,
        subject=f"server_id={_SERVER}",
    ),
    "export": _Case(
        route="/api/communities/{community_id}/servers/{server_id}/export",
        url=f"{_SERVER_PATH}/export",
        dependency=get_export_server,
        use_case=_Export(),
        declared=None,
        subject=f"server_id={_SERVER}",
    ),
    "backup": _Case(
        route=(
            "/api/communities/{community_id}/servers/{server_id}"
            "/backups/{backup_id}/download"
        ),
        url=f"{_SERVER_PATH}/backups/{uuid.uuid4()}/download",
        dependency=get_download_backup,
        use_case=_Backup(),
        declared=_SIZE,
        subject=f"server_id={_SERVER}",
    ),
    "resource-pack": _Case(
        route="/api/resource-packs/{resource_pack_id}/download",
        url=f"/api/resource-packs/{_PACK.id.value}/download",
        dependency=get_download_resource_pack,
        use_case=_ResourcePack(),
        declared=_SIZE,
        subject=f"resource_pack_id={_PACK.id.value}",
    ),
    "public-resource-pack": _Case(
        route="/api/public/resource-packs/{resource_pack_id}/{filename:rest_of_path}",
        url=f"/api/public/resource-packs/{_PACK.id.value}/{_PACK.filename}",
        dependency=get_download_resource_pack,
        use_case=_ResourcePack(),
        declared=_SIZE,
        subject=f"resource_pack_id={_PACK.id.value}",
    ),
}


class _Member(MembershipVisibility):
    async def is_member(self, *, user_id: UserId, community_id: CommunityId) -> bool:
        return True


class _Allowed(PermissionChecker):
    async def can(
        self, *, user: AuthUser, operation: Permission, resource: ResourceRef
    ) -> bool:
        return True


class _Authenticated:
    """Accepts any Bearer token, the download gates' first transport."""

    def __init__(self, user: User) -> None:
        self._user = user

    async def __call__(self, *, access_token: str) -> Authentication:
        return Authentication(user=self._user, expires_at=_NOW)


def _admit_everyone(app: FastAPI) -> None:
    """Let a Bearer caller through every gate these downloads use."""

    user = make_user()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_authenticate_request] = lambda: _Authenticated(user)
    app.dependency_overrides[get_membership_visibility] = _Member
    app.dependency_overrides[get_permission_checker] = _Allowed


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


@dataclass(frozen=True)
class _Fetched:
    status: int
    headers: httpx2.Headers
    received: bytes
    # The error the client raised reading the body; ``None`` for a complete one.
    incomplete: httpx2.RemoteProtocolError | None


async def _fetch(app: FastAPI, case: _Case) -> _Fetched:
    _admit_everyone(app)
    app.dependency_overrides[case.dependency] = lambda: case.use_case
    received = bytearray()
    incomplete = None
    async with _served(app) as port:
        async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            headers = {"Authorization": "Bearer t"}
            async with client.stream("GET", case.url, headers=headers) as response:
                try:
                    async for chunk in response.aiter_raw():
                        received += chunk
                except httpx2.RemoteProtocolError as exc:
                    incomplete = exc
    return _Fetched(response.status_code, response.headers, bytes(received), incomplete)


@pytest.mark.parametrize("case", _CASES.values(), ids=_CASES.keys())
async def test_a_store_failure_mid_body_is_an_incomplete_transfer(
    shared_app: FastAPI, case: _Case
) -> None:
    fetched = await _fetch(shared_app, case)

    assert fetched.status == 200
    assert fetched.received == _FIRST
    # Not a well-formed body: the client reports the transfer as incomplete.
    assert fetched.incomplete is not None
    if case.declared is None:
        assert "content-length" not in fetched.headers
    else:
        assert fetched.headers["content-length"] == str(case.declared)


@pytest.mark.parametrize("case", _CASES.values(), ids=_CASES.keys())
async def test_a_store_failure_mid_body_is_logged_once_naming_the_download(
    shared_app: FastAPI, case: _Case, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger=_STREAMING_LOGGER):
        await _fetch(shared_app, case)

    records = [
        r
        for r in caplog.records
        if r.name == _STREAMING_LOGGER and r.levelno == logging.ERROR
    ]
    assert len(records) == 1, [r.getMessage() for r in records]
    message = records[0].getMessage()
    assert case.route in message
    assert case.subject in message
