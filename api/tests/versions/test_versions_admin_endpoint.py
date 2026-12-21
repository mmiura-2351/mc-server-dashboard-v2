"""Platform-admin operational endpoints for the versions context (issue #286).

In-process via TestClient with the use cases overridden by fakes (no network).
Covers: the manual catalog refresh (all / one type / unknown-type 404), the
JAR-pool stats read, the platform-admin gate (non-admin -> 403), and the refresh
audit record.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import errno
import logging
import os
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mc_server_dashboard_api.audit.domain import operations as ops
from mc_server_dashboard_api.dependencies import (
    get_audit_recorder,
    get_catalog_refresh,
    get_current_user,
    get_jar_pool_gc,
    get_jar_pool_stats,
)
from mc_server_dashboard_api.gc_pass import ResumePoint
from mc_server_dashboard_api.identity.domain.entities import User
from mc_server_dashboard_api.identity.domain.value_objects import (
    EmailAddress,
    UserId,
    Username,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.adapters.ownership import (
    OWNER_MARKER,
    FsStoreOwnership,
    ObjectStoreOwnership,
)
from mc_server_dashboard_api.storage.domain.errors import ObjectStoreUnreachableError
from mc_server_dashboard_api.storage.domain.port import JarPoolStats, JarStore
from mc_server_dashboard_api.versions.adapters.clock import SystemClock
from mc_server_dashboard_api.versions.adapters.storage_jar_pool import StorageJarPool
from mc_server_dashboard_api.versions.application.jar_gc import (
    JarGcResult,
    RunJarPoolGc,
)
from mc_server_dashboard_api.versions.application.jar_pool_stats import GetJarPoolStats
from mc_server_dashboard_api.versions.domain.errors import (
    StoreNotOwnedError,
    UnknownServerTypeError,
)
from mc_server_dashboard_api.versions.domain.jar_references import LiveJarReferences
from mc_server_dashboard_api.versions.domain.store_ownership import StoreOwnership
from mc_server_dashboard_api.versions.domain.value_objects import ServerType
from tests.storage.fake_s3 import FakeS3Store
from tests.storage.faulty_s3 import Faults, faulty_s3_factory
from tests.store_ownership import FakeStoreOwnership


class _FakeRefresh:
    def __init__(self) -> None:
        self.calls: list[ServerType | None] = []

    async def __call__(self, *, server_type: ServerType | None) -> list[ServerType]:
        self.calls.append(server_type)
        if server_type is None:
            return list(ServerType)
        return [server_type]


class _UnknownTypeRefresh:
    async def __call__(self, *, server_type: ServerType | None) -> list[ServerType]:
        raise UnknownServerTypeError("forge")


class _FakeStats:
    async def __call__(self) -> JarPoolStats:
        return JarPoolStats(count=3, total_bytes=4096)


class _FakeGc:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self) -> JarGcResult:
        self.calls += 1
        return JarGcResult(scanned=5, deleted=2, freed_bytes=2048, failed=1)


_REFUSAL = (
    "jar-pool GC refused: the store owner marker mcsd-owner.json names "
    "installation x, but this database is installation y"
)


class _RefusedGc:
    async def __call__(self) -> JarGcResult:
        raise StoreNotOwnedError(_REFUSAL)


class _RecordingRecorder:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def record(self, event: object) -> None:
        self.events.append(event)


class _NoReferences(LiveJarReferences):
    async def live(self) -> set[str]:
        return set()


def _store_down() -> tuple[JarStore, StoreOwnership]:
    """The object store and its owner marker, over a bucket that answers nothing."""

    faults = Faults()
    faults.always()
    factory = faulty_s3_factory(FakeS3Store(), faults)
    return ObjectStorage(factory), ObjectStoreOwnership(factory, bucket="mcsd")


def _fs_marker_down(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[JarStore, StoreOwnership]:
    """The fs store and its owner marker, wired as the app wires them, whose
    marker read fails with EIO, as on a mount whose device went away."""

    read_bytes = Path.read_bytes

    def _read_bytes(path: Path) -> bytes:
        if path.name == OWNER_MARKER:
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", _read_bytes)
    ownership = FsStoreOwnership(root)
    return FsStorage(root, ownership=ownership), ownership


def _user(*, admin: bool) -> User:
    return User(
        id=UserId(uuid.uuid4()),
        username=Username("tester"),
        email=EmailAddress("tester@example.test"),
        password_hash="x",
        is_platform_admin=admin,
        created_at=dt.datetime.now(dt.UTC),
        updated_at=dt.datetime.now(dt.UTC),
    )


_shared_app: FastAPI


@pytest.fixture(autouse=True)
def _bind_shared_app(shared_app: FastAPI) -> None:
    global _shared_app
    _shared_app = shared_app


def _client(
    *,
    admin: bool = True,
    refresh: object | None = None,
    stats: object | None = None,
    gc: object | None = None,
    recorder: object | None = None,
) -> TestClient:
    app = _shared_app
    app.dependency_overrides.clear()
    app.dependency_overrides[get_current_user] = lambda: _user(admin=admin)
    if refresh is not None:
        app.dependency_overrides[get_catalog_refresh] = lambda: refresh
    if stats is not None:
        app.dependency_overrides[get_jar_pool_stats] = lambda: stats
    if gc is not None:
        app.dependency_overrides[get_jar_pool_gc] = lambda: gc
    if recorder is not None:
        app.dependency_overrides[get_audit_recorder] = lambda: recorder
    return TestClient(app)


def test_refresh_all_returns_invalidated_catalogs() -> None:
    refresh = _FakeRefresh()
    client = _client(refresh=refresh, recorder=_RecordingRecorder())
    with client:
        resp = client.post("/api/versions/refresh")
    assert resp.status_code == 200
    assert set(resp.json()["invalidated"]) == {
        "vanilla",
        "paper",
        "fabric",
        "forge",
        "neoforge",
    }
    assert refresh.calls == [None]


def test_refresh_one_type_filters() -> None:
    refresh = _FakeRefresh()
    client = _client(refresh=refresh, recorder=_RecordingRecorder())
    with client:
        resp = client.post("/api/versions/refresh?server_type=paper")
    assert resp.status_code == 200
    assert resp.json()["invalidated"] == ["paper"]
    assert refresh.calls == [ServerType.PAPER]


def test_refresh_unknown_type_is_404() -> None:
    client = _client(refresh=_UnknownTypeRefresh(), recorder=_RecordingRecorder())
    with client:
        resp = client.post("/api/versions/refresh?server_type=forge")
    assert resp.status_code == 404
    assert resp.json()["reason"] == "unknown_server_type"


def test_refresh_requires_platform_admin() -> None:
    client = _client(admin=False, refresh=_FakeRefresh())
    with client:
        resp = client.post("/api/versions/refresh")
    assert resp.status_code == 403


def test_refresh_is_audited() -> None:
    recorder = _RecordingRecorder()
    client = _client(refresh=_FakeRefresh(), recorder=recorder)
    with client:
        resp = client.post("/api/versions/refresh")
    assert resp.status_code == 200
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.VERSION_REFRESH  # type: ignore[attr-defined]


def test_jar_pool_stats_returns_count_and_bytes() -> None:
    client = _client(stats=_FakeStats())
    with client:
        resp = client.get("/api/versions/jar-pool/stats")
    assert resp.status_code == 200
    assert resp.json() == {"count": 3, "total_bytes": 4096}


def test_jar_pool_stats_requires_platform_admin() -> None:
    client = _client(admin=False, stats=_FakeStats())
    with client:
        resp = client.get("/api/versions/jar-pool/stats")
    assert resp.status_code == 403


def test_jar_pool_stats_during_a_store_outage_is_503_storage_unavailable() -> None:
    # The stats read lists the store's JARs, so an outage answers the 503 every
    # other store read answers, not a 500 (issue #4395).
    jars, _ = _store_down()
    client = _client(stats=GetJarPoolStats(pool=StorageJarPool(jars=jars)))
    with client:
        resp = client.get("/api/versions/jar-pool/stats")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_jar_pool_gc_returns_scanned_deleted_freed_failed() -> None:
    # A pass skips a JAR whose delete failed and still answers 200, so the
    # response must count those, or the caller cannot tell (issue #3871).
    gc = _FakeGc()
    client = _client(gc=gc, recorder=_RecordingRecorder())
    with client:
        resp = client.post("/api/versions/jar-pool/gc")
    assert resp.status_code == 200
    assert resp.json() == {
        "scanned": 5,
        "deleted": 2,
        "freed_bytes": 2048,
        "failed": 1,
    }
    assert gc.calls == 1


def test_jar_pool_gc_requires_platform_admin() -> None:
    client = _client(admin=False, gc=_FakeGc())
    with client:
        resp = client.post("/api/versions/jar-pool/gc")
    assert resp.status_code == 403


def test_jar_pool_gc_is_audited() -> None:
    recorder = _RecordingRecorder()
    client = _client(gc=_FakeGc(), recorder=recorder)
    with client:
        resp = client.post("/api/versions/jar-pool/gc")
    assert resp.status_code == 200
    assert len(recorder.events) == 1
    event = recorder.events[0]
    assert event.operation == ops.VERSION_JAR_GC  # type: ignore[attr-defined]


def test_jar_pool_gc_refused_on_a_store_another_database_owns_is_409(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A refused pass deleted nothing, so the admin must not read a result as if
    # the pool had been collected, and nothing is audited as done (issue #3870).
    # The reason, naming the marker and both installations, reaches the admin and
    # the log alike.
    recorder = _RecordingRecorder()
    client = _client(gc=_RefusedGc(), recorder=recorder)
    with caplog.at_level(logging.ERROR), client:
        resp = client.post("/api/versions/jar-pool/gc")
    assert resp.status_code == 409
    assert resp.json()["reason"] == "store_not_owned"
    assert resp.json()["detail"] == _REFUSAL
    assert recorder.events == []
    assert any(
        rec.levelno == logging.ERROR and _REFUSAL in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.parametrize("backend", ["object", "fs"])
def test_jar_pool_gc_during_a_store_outage_is_503_storage_unavailable(
    backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pass first reads the store's owner marker, which the outage fails before
    # the JARs are listed: the real marker, as the app binds it, or the route is
    # never reached the way production reaches it (issue #4395).
    if backend == "object":
        jars, ownership = _store_down()
    else:
        jars, ownership = _fs_marker_down(tmp_path, monkeypatch)
    gc = RunJarPoolGc(
        pool=StorageJarPool(jars=jars),
        references=_NoReferences(),
        clock=SystemClock(),
        ownership=ownership,
        resume_point=ResumePoint(),
    )
    client = _client(gc=gc, recorder=_RecordingRecorder())
    with client:
        resp = client.post("/api/versions/jar-pool/gc")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"


def test_jar_pool_gc_whose_delete_gets_no_answer_is_503_storage_unavailable() -> None:
    # The store answered the listing, then gave no answer to the delete of an old
    # orphan: the pass ends there (issue #3871), and the route answers the 503 of
    # any other outage rather than a 500 (issue #4395).
    faults = Faults()
    stored_at = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)
    store = FakeS3Store(clock=lambda: stored_at)
    pool = StorageJarPool(jars=ObjectStorage(faulty_s3_factory(store, faults)))
    asyncio.run(pool.put(b"orphan"))
    faults.when = lambda op, key: op == "delete_object"
    faults.error = ObjectStoreUnreachableError
    gc = RunJarPoolGc(
        pool=pool,
        references=_NoReferences(),
        clock=SystemClock(),
        ownership=FakeStoreOwnership(),
        resume_point=ResumePoint(),
    )
    client = _client(gc=gc, recorder=_RecordingRecorder())
    with client:
        resp = client.post("/api/versions/jar-pool/gc")
    assert resp.status_code == 503
    assert resp.json()["reason"] == "storage_unavailable"
