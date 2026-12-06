"""One API process per database, on a real PostgreSQL (issue #3903).

Runs only when ``MCD_TEST_DATABASE_URL`` is set; skipped otherwise (TESTING.md
Section 5). The suite stands in for the lock (``tests/conftest.py``); these tests
take the real one. A second API's sweep would delete the first one's staging,
which only the first process pins, so the second refuses to start before it
touches the store. The operator commands take no lock and run alongside. While
serving, a lock lost with its session is taken again, and a lock another session
took in between stops the process.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from mc_server_dashboard_api import integrity_sweep_cli
from mc_server_dashboard_api.app import create_app
from mc_server_dashboard_api.config import DatabaseSettings, load_settings
from mc_server_dashboard_api.core.adapters import api_process_lock
from mc_server_dashboard_api.core.adapters.api_process_lock import (
    API_PROCESS_LOCK_KEY,
    ApiProcessLockHeldError,
    take_api_process_lock,
)
from tests.integration.migrate import downgrade_base, upgrade_head

_DB_URL = os.environ.get("MCD_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    _DB_URL is None, reason="MCD_TEST_DATABASE_URL not set (no real database)"
)

_HOLDER_PID_SQL = text(
    "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted"
    " AND objsubid = 1 AND database = (SELECT oid FROM pg_database"
    " WHERE datname = current_database())"
    " AND ((classid::bigint << 32) | objid::bigint) = :key"
)


@pytest.fixture
async def admin() -> AsyncIterator[AsyncEngine]:
    """An engine on the same database, to read and end the lock's sessions."""

    assert _DB_URL is not None
    engine = create_async_engine(_DB_URL, isolation_level="AUTOCOMMIT")
    try:
        yield engine
    finally:
        await engine.dispose()


async def _holder_pid(admin: AsyncEngine) -> int | None:
    async with admin.connect() as conn:
        pid: int | None = await conn.scalar(
            _HOLDER_PID_SQL, {"key": API_PROCESS_LOCK_KEY}
        )
        return pid


async def _terminate(admin: AsyncEngine, pid: int) -> None:
    async with admin.connect() as conn:
        # With a timeout it waits for the backend to exit, and its locks go
        # with it.
        assert await conn.scalar(
            text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid}
        )


def _must_not_stop() -> None:
    raise AssertionError("the API process stopped itself")


async def test_a_second_api_refuses_to_start_and_the_cli_runs_alongside(
    admin: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert _DB_URL is not None
    await downgrade_base(_DB_URL)
    await upgrade_head(_DB_URL)
    monkeypatch.setenv("MCD_API_DATABASE__URL", _DB_URL)
    monkeypatch.setenv("MCD_API_STORAGE__BACKEND", "fs")
    monkeypatch.setenv("MCD_API_STORAGE__FS__ROOT", str(tmp_path))
    monkeypatch.setattr(
        "mc_server_dashboard_api.app.take_api_process_lock", take_api_process_lock
    )
    monkeypatch.setattr(api_process_lock, "_ACQUIRE_BUDGET_SECONDS", 0.5)
    monkeypatch.setattr(api_process_lock, "_stop_this_process", _must_not_stop)
    # Staging only the first process pins: any sweep in another process
    # deletes it.
    staging = tmp_path / "communities" / "c" / "servers" / "s" / "incoming" / "t"
    try:
        first = create_app()
        async with first.router.lifespan_context(first):
            staging.mkdir(parents=True)

            second = create_app()
            with caplog.at_level(logging.ERROR, logger=api_process_lock.__name__):
                with pytest.raises(ApiProcessLockHeldError):
                    async with second.router.lifespan_context(second):
                        pass

            assert staging.is_dir()
            first_pid = await _holder_pid(admin)
            assert first_pid is not None
            [error] = [
                r
                for r in caplog.records
                if r.name == api_process_lock.__name__ and r.levelno == logging.ERROR
            ]
            assert f"pg_terminate_backend({first_pid})" in error.getMessage()
            await integrity_sweep_cli.run(load_settings(None), server_id=None)

        third = create_app()
        async with third.router.lifespan_context(third):
            assert await _holder_pid(admin) is not None
    finally:
        await downgrade_base(_DB_URL)


async def test_a_lock_lost_with_its_session_is_taken_again(
    admin: AsyncEngine,
) -> None:
    assert _DB_URL is not None
    stops: list[None] = []
    held = await take_api_process_lock(
        DatabaseSettings(url=_DB_URL), on_taken_by_another=lambda: stops.append(None)
    )
    try:
        lost_pid = await _holder_pid(admin)
        assert lost_pid is not None
        await _terminate(admin, lost_pid)

        await held.verify()

        new_pid = await _holder_pid(admin)
        assert new_pid is not None and new_pid != lost_pid
        assert stops == []
    finally:
        await held.release()


async def test_a_lock_another_session_took_stops_the_process(
    admin: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    assert _DB_URL is not None
    stops: list[None] = []
    held = await take_api_process_lock(
        DatabaseSettings(url=_DB_URL), on_taken_by_another=lambda: stops.append(None)
    )
    try:
        lost_pid = await _holder_pid(admin)
        assert lost_pid is not None
        await _terminate(admin, lost_pid)
        async with admin.connect() as other:
            assert await other.scalar(
                text("SELECT pg_try_advisory_lock(:key)"),
                {"key": API_PROCESS_LOCK_KEY},
            )
            other_pid = await other.scalar(text("SELECT pg_backend_pid()"))

            with caplog.at_level(logging.ERROR, logger=api_process_lock.__name__):
                await held.verify()

            await other.scalar(
                text("SELECT pg_advisory_unlock(:key)"), {"key": API_PROCESS_LOCK_KEY}
            )
        assert stops == [None]
        [error] = [
            r
            for r in caplog.records
            if r.name == api_process_lock.__name__ and r.levelno == logging.ERROR
        ]
        assert re.search(rf"\bpid {other_pid}\b", error.getMessage())
    finally:
        await held.release()
