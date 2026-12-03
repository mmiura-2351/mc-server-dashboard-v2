"""The app builds one storage adapter, and every caller shares it (#3893, #3903).

A publish keeps the sweep off the snapshot it is still filling by registering it
on the adapter instance, in memory (STORAGE.md Section 4.3). That holds only while
the sweep and every publisher use the same instance, so the app must build exactly
one and hand that one to the sweep loop, to the request path, and to the
scheduler's and the reconciler's file stores, whose ``write_file`` can publish a
first snapshot. Those two are wired only with the control plane on.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import Request

from mc_server_dashboard_api import dependencies
from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.fleet.adapters.drain_store import (
    SqlAlchemyWorkerDrainStore,
)
from mc_server_dashboard_api.fleet.domain.value_objects import WorkerId
from mc_server_dashboard_api.servers.adapters.file_store import (
    StorageFileStoreAdapter,
)
from mc_server_dashboard_api.servers.application.reconciler import RunReconcilerTick
from mc_server_dashboard_api.servers.application.schedule_runner import (
    RunScheduleTick,
)
from mc_server_dashboard_api.storage.adapters.fs import FsStorage
from mc_server_dashboard_api.storage.adapters.object_store import ObjectStorage
from mc_server_dashboard_api.storage.domain.port import Storage
from tests.storage.fake_s3 import FakeS3Store, fake_s3_factory


def _use_backend(backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", backend)
    if backend == "fs":
        monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path))
        return
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__ENDPOINT", "http://s3.invalid:8333")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__BUCKET", "mcsd")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__ACCESS_KEY", "ak")
    monkeypatch.setenv("MCD_API_STORAGE__OBJECT__SECRET_KEY", "sk")
    backing = FakeS3Store()
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.make_s3_client_factory",
        lambda **_kwargs: fake_s3_factory(backing),
    )


def _use_control_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCD_API_CONTROL__ENABLED", "true")
    monkeypatch.setenv("MCD_API_CONTROL__WORKER_CREDENTIAL", "shared-worker-secret")
    monkeypatch.setenv("MCD_API_SERVER__GRPC_PORT", "0")
    monkeypatch.setenv("MCD_API_SERVER__HOST", "127.0.0.1")

    async def _drained(self: SqlAlchemyWorkerDrainStore) -> frozenset[WorkerId]:
        return frozenset()

    monkeypatch.setattr(SqlAlchemyWorkerDrainStore, "drained", _drained)


def _capturing(into: list[Any]) -> Callable[..., Awaitable[None]]:
    """A loop that records what it was handed and returns."""

    async def _capture(target: object, **_kwargs: object) -> None:
        into.append(target)

    return _capture


class _RecordedFileStore(StorageFileStoreAdapter):
    def __init__(self, *, storage: Storage) -> None:
        super().__init__(storage=storage)
        self.wrapped = storage


@pytest.mark.parametrize(
    ("backend", "adapter"), [("fs", FsStorage), ("object", ObjectStorage)]
)
async def test_the_app_builds_one_storage_adapter_for_every_caller(
    backend: str,
    adapter: type[FsStorage | ObjectStorage],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[object] = []

    class _Recorded(adapter):  # type: ignore[valid-type,misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    swept: list[object] = []
    schedule_runners: list[RunScheduleTick] = []
    reconcilers: list[RunReconcilerTick] = []

    _use_backend(backend, tmp_path, monkeypatch)
    _use_control_plane(monkeypatch)
    monkeypatch.setattr(f"mc_server_dashboard_api.app.{adapter.__name__}", _Recorded)
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.StorageFileStoreAdapter", _RecordedFileStore
    )
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.run_storage_sweep_loop", _capturing(swept)
    )
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.run_schedule_loop", _capturing(schedule_runners)
    )
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.run_reconciler_loop", _capturing(reconcilers)
    )
    app = create_app()

    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        request = Request({"type": "http", "app": app, "headers": []})
        served = dependencies.get_storage(request)
        (schedule_runner,) = schedule_runners
        (reconciler,) = reconcilers
        # Both build their StartServer per action, so build one each.
        scheduled = schedule_runner.make_execute().start_server.file_store
        reconciled = reconciler.make_start_server().file_store

    assert isinstance(scheduled, _RecordedFileStore)
    assert scheduled.wrapped is built[0]
    assert isinstance(reconciled, _RecordedFileStore)
    assert reconciled.wrapped is built[0]
    assert len(built) == 1
    assert served is built[0]
    assert swept == [built[0].sweep]  # type: ignore[attr-defined]
