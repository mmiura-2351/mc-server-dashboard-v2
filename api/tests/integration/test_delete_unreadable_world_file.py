"""A server delete that meets one unreadable file in the stored world.

The delete first packs the world into ``final.tar.gz`` and refuses while a file
cannot be read, answering 503 ``storage_unavailable``. Each failed attempt must say
which server and which file stopped it, in the log, and leave an ``error`` row in
the audit.

Drives the real app on the real database, once per storage backend: the fs
adapter, whose file fails its read with EIO as a bad block does, and the object
adapter over the in-memory S3 fake, whose body for the file is cut short.

Runs only when ``MCD_TEST_DATABASE_URL`` is set (the CI Postgres service);
skipped otherwise (TESTING.md Section 5).
"""

from __future__ import annotations

import datetime as dt
import errno
import logging
import os
import tarfile
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.community.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as CommunityUnitOfWork,
)
from mc_server_dashboard_api.community.domain.entities import Community
from mc_server_dashboard_api.community.domain.permission_checker import (
    MembershipVisibility,
    PermissionChecker,
)
from mc_server_dashboard_api.community.domain.value_objects import (
    CommunityId as CommunityCommunityId,
)
from mc_server_dashboard_api.community.domain.value_objects import CommunityName
from mc_server_dashboard_api.core.adapters.database import create_session_factory
from mc_server_dashboard_api.dependencies import (
    get_current_user,
    get_membership_visibility,
    get_permission_checker,
)
from mc_server_dashboard_api.fleet.adapters.real_time_events import (
    InProcessRealTimeEvents,
)
from mc_server_dashboard_api.servers.adapters.unit_of_work import (
    SqlAlchemyUnitOfWork as ServersUnitOfWork,
)
from mc_server_dashboard_api.servers.application.manage_server import CreateServer
from mc_server_dashboard_api.servers.domain.entities import Server
from mc_server_dashboard_api.servers.domain.ports import PortRange
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.port import Storage
from mc_server_dashboard_api.storage.domain.value_objects import (
    CommunityId as StorageCommunityId,
)
from mc_server_dashboard_api.storage.domain.value_objects import (
    ServerId as StorageServerId,
)
from tests.identity.fakes import make_user
from tests.integration.migrate import downgrade_base, upgrade_head
from tests.servers.fakes import FakeClock, FakeFileStore, FakeVersionValidator
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory
from tests.storage.helpers import publish

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_NOW = dt.datetime(2026, 6, 4, 12, 0, tzinfo=dt.timezone.utc)
_UNREADABLE = "world/level.dat"
_WORLD = {"server.properties": b"motd=x\n", _UNREADABLE: b"L" * 5000}


@pytest.fixture
async def engine(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    assert _DB_URL is not None
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    eng = create_async_engine(_DB_URL)
    try:
        yield eng
    finally:
        await eng.dispose()
        await downgrade_base(_DB_URL)


class _BadBlock:
    """A file whose open succeeds and whose read fails with EIO, as a bad block's.

    The error names no file, as the kernel's does not.
    """

    def __enter__(self) -> _BadBlock:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        raise OSError(errno.EIO, os.strerror(errno.EIO))


@dataclass
class _Backend:
    # Publishes the world on the store the app is configured for.
    storage: Storage
    # Makes ``_UNREADABLE`` in the published world unreadable.
    break_file: Any


@pytest.fixture(params=["fs", "object"])
def backend(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> _Backend:
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", request.param)
    if request.param == "fs":
        root = tmp_path / "store"
        monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(root))
        real_open = tarfile.bltn_open  # type: ignore[attr-defined]

        def _open(name: object, *args: Any, **kwargs: Any) -> Any:
            if str(name).endswith(_UNREADABLE):
                return _BadBlock()
            return real_open(name, *args, **kwargs)

        return _Backend(
            storage=FsStorage(root),
            break_file=lambda: monkeypatch.setattr(tarfile, "bltn_open", _open),
        )
    backing = FakeS3Store()
    for key, value in {
        "ENDPOINT": "http://s3.invalid",
        "BUCKET": "mcsd",
        "ACCESS_KEY": "ak",
        "SECRET_KEY": "sk",
    }.items():
        monkeypatch.setenv(f"MCD_API_STORAGE__OBJECT__{key}", value)
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.make_s3_client_factory",
        lambda **_kwargs: fake_s3_factory(backing),
    )

    def _cut_short() -> None:
        key = next(k for k in backing.objects if k.endswith(f"/{_UNREADABLE}"))
        # Every read of the body ends after 5 bytes.
        backing.read_aborts[key] = [5] * 10

    return _Backend(
        storage=ObjectStorage(fake_s3_factory(backing)), break_file=_cut_short
    )


async def _create_server(engine: AsyncEngine) -> Server:
    factory = create_session_factory(engine)
    community = Community(
        id=CommunityCommunityId(uuid.uuid4()),
        name=CommunityName("guild"),
        created_at=_NOW,
        updated_at=_NOW,
    )
    async with CommunityUnitOfWork(factory) as community_uow:
        await community_uow.communities.add(community)
        await community_uow.commit()
    return await CreateServer(
        uow=ServersUnitOfWork(factory, InProcessRealTimeEvents()),
        clock=FakeClock(_NOW),
        version_validator=FakeVersionValidator(),
        file_store=FakeFileStore(),
        port_range=PortRange(start=25565, end=25664),
    )(
        community_id=CommunityId(community.id.value),
        name="survival",
        mc_edition="java",
        mc_version="1.21.1",
        server_type="vanilla",
        config={},
    )


class _AlwaysMember(MembershipVisibility):
    async def is_member(self, *, user_id: object, community_id: object) -> bool:
        return True


class _AlwaysAllow(PermissionChecker):
    async def can(self, *, user: object, operation: object, resource: object) -> bool:
        return True


async def _delete_with_an_unreadable_file(
    engine: AsyncEngine, backend: _Backend
) -> Server:
    """Publish the world, make one file unreadable, and delete the server twice."""

    server = await _create_server(engine)
    app = create_app()
    user = make_user()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_membership_visibility] = _AlwaysMember
    app.dependency_overrides[get_permission_checker] = _AlwaysAllow
    with TestClient(app) as client:
        await publish(
            backend.storage,  # type: ignore[arg-type]
            StorageCommunityId(server.community_id.value),
            StorageServerId(server.id.value),
            _WORLD,
            chunk=65536,
        )
        backend.break_file()
        path = f"/api/communities/{server.community_id.value}/servers/{server.id.value}"
        for _ in range(2):
            resp = client.delete(path)
            assert resp.status_code == 503, resp.text
            assert resp.json()["reason"] == "storage_unavailable"
    async with ServersUnitOfWork(create_session_factory(engine)) as uow:
        assert await uow.servers.get_by_id(server.id) is not None
    return server


async def test_each_refused_delete_logs_the_server_and_the_unreadable_file(
    engine: AsyncEngine, backend: _Backend, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        server = await _delete_with_an_unreadable_file(engine, backend)

    named = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and getattr(record, "server_id", None) == str(server.id.value)
        and _UNREADABLE in record.getMessage()
    ]
    assert len(named) == 2, [r.getMessage() for r in caplog.records]


async def test_each_refused_delete_is_audited_as_an_error(
    engine: AsyncEngine, backend: _Backend
) -> None:
    server = await _delete_with_an_unreadable_file(engine, backend)

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT operation, outcome, community_id, target_type, target_id "
                    "FROM audit_log ORDER BY created_at"
                )
            )
        ).all()
    assert [tuple(row) for row in rows] == [
        (
            ops.SERVER_DELETE,
            "error",
            server.community_id.value,
            ops.TARGET_SERVER,
            server.id.value,
        )
    ] * 2
