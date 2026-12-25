"""The app finishes the restores a killed API left, in the background at its start."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest

from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.servers.adapters.lifecycle_lock import PgLifecycleLock
from mc_server_dashboard_api.servers.application.backups import RestoreBackup
from mc_server_dashboard_api.servers.domain.value_objects import CommunityId, ServerId


async def test_the_pass_runs_at_startup_under_the_lifecycle_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path))
    server = (CommunityId(uuid.uuid4()), ServerId(uuid.uuid4()))
    finished: list[tuple[RestoreBackup, CommunityId, ServerId]] = []

    class _Pass:
        def __init__(self, **kwargs: Any) -> None:
            self.finish = kwargs["finish"]

        async def __call__(self) -> None:
            await self.finish(*server)

    async def _finish(
        self: RestoreBackup, community_id: CommunityId, server_id: ServerId
    ) -> None:
        finished.append((self, community_id, server_id))

    monkeypatch.setattr("mc_server_dashboard_api.app.FinishInterruptedRestores", _Pass)
    monkeypatch.setattr(RestoreBackup, "finish", _finish)
    app = create_app()

    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)

    [(restore, *ids)] = finished
    assert tuple(ids) == server
    assert isinstance(restore.lifecycle_lock, PgLifecycleLock)
